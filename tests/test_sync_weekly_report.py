from contextlib import closing
from datetime import date
import json
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

import pytest

from casemgr.cases import seed_tenants
from casemgr.config import load_config
from casemgr.db import connect
from scripts.sync_weekly_report import publish, report_rows, targets


def test_report_uses_selected_tenant_and_never_creates_missing_database(tmp_path):
    config_path = Path(__file__).resolve().parent / "fixtures" / "config"
    config = load_config(config_path)
    tenant_code, other_code = [tenant["code"] for tenant in config.tenants[:2]]
    db = tmp_path / "source.db"
    day = date(2026, 10, 14)

    with pytest.raises(ValueError, match="existing absolute file"):
        report_rows(db, config_path, tenant_code, day, day)
    assert not db.exists()

    with closing(connect(db)) as connection:
        seed_tenants(connection, config)
        for code, contact_date in [(tenant_code, day.isoformat()), (other_code, day.isoformat()),
                                   (tenant_code, "2026-10-15")]:
            connection.execute(
                "INSERT INTO cases (tenant_id, case_no, company_name, company_norm, first_contact_on)"
                " SELECT id, ?, 'Private client', 'private client', ? FROM tenants WHERE code = ?",
                (contact_date, contact_date, code),
            )
        connection.commit()

    rows = report_rows(db, config_path, tenant_code, day, day)
    assert ["新案件數", 1] in rows
    assert ["可行性評估", 2] in rows
    assert "Private client" not in str(rows)


def test_publish_writes_one_raw_batch_to_dedicated_tab():
    rows = [["指標", "數值"], ["新案件數", 1]]
    with patch("scripts.sync_weekly_report.urlopen") as request_mock:
        publish("test_sheet", "test_token", rows)

    request = request_mock.call_args.args[0]
    assert request.full_url.endswith("/test_sheet/values:batchUpdate")
    assert json.loads(request.data) == {
        "valueInputOption": "RAW",
        "data": [{"range": "'主管週報'!A1:B2", "values": rows}],
    }


def test_publish_explains_google_errors():
    body = json.dumps({"error": {"message": "Unable to parse range: '主管週報'!A1:B2"}}).encode("utf-8")
    error = HTTPError("https://sheets.googleapis.com", 400, "Bad Request", {}, BytesIO(body))
    with patch("scripts.sync_weekly_report.urlopen", side_effect=error):
        with pytest.raises(ValueError, match="HTTP 400: Unable to parse range.*tab named 主管週報"):
            publish("test_sheet", "test_token", [["指標", "數值"], ["新案件數", 1]])


def test_targets_pair_tenants_with_spreadsheets_in_order():
    assert targets("LY, NX,MQ", "a,b,c", False) == [("LY", "a"), ("NX", "b"), ("MQ", "c")]
    assert targets("LY", "a", False) == [("LY", "a")]
    assert targets("LY,NX", "", True) == [("LY", ""), ("NX", "")]
    with pytest.raises(ValueError, match="one spreadsheet per tenant"):
        targets("LY,NX", "a", False)
    with pytest.raises(ValueError, match="more than once"):
        targets("LY,LY", "a,b", False)
