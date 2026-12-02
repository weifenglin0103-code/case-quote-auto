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
from scripts.sync_weekly_report import publish, report_rows, tab_name, targets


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


def _responses(*bodies):
    from unittest.mock import MagicMock
    out = []
    for body in bodies:
        resp = MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(body).encode("utf-8")
        out.append(resp)
    return out


def test_publish_writes_one_raw_batch_to_existing_tab():
    rows = [["指標", "數值"], ["新案件數", 1]]
    with patch("scripts.sync_weekly_report.urlopen",
               side_effect=_responses({"sheets": [{"properties": {"title": "主管週報"}}]}, {})) as request_mock:
        publish("test_sheet", "test_token", rows)

    assert request_mock.call_count == 2
    request = request_mock.call_args.args[0]
    assert request.full_url.endswith("/test_sheet/values:batchUpdate")
    assert json.loads(request.data) == {
        "valueInputOption": "RAW",
        "data": [{"range": "'主管週報'!A1:B2", "values": rows}],
    }


def test_publish_adds_missing_tab_before_writing():
    rows = [["指標", "數值"], ["公司", "木七空間設計"]]
    with patch("scripts.sync_weekly_report.urlopen",
               side_effect=_responses({"sheets": [{"properties": {"title": "需求單"}}]}, {}, {})) as request_mock:
        publish("test_sheet", "test_token", rows, "主管週報_木七空間設計")

    add, write = [c.args[0] for c in request_mock.call_args_list[1:]]
    assert json.loads(add.data) == {"requests": [{"addSheet": {"properties": {"title": "主管週報_木七空間設計"}}}]}
    assert json.loads(write.data)["data"][0]["range"] == "'主管週報_木七空間設計'!A1:B2"


def test_publish_explains_google_errors():
    body = json.dumps({"error": {"message": "Unable to parse range"}}).encode("utf-8")
    error = HTTPError("https://sheets.googleapis.com", 400, "Bad Request", {}, BytesIO(body))
    with patch("scripts.sync_weekly_report.urlopen", side_effect=error):
        with pytest.raises(ValueError, match="HTTP 400: Unable to parse range.*tab name"):
            publish("test_sheet", "test_token", [["指標", "數值"], ["新案件數", 1]])


def test_targets_pair_tenants_with_spreadsheets():
    assert targets("LY, NX,MQ", "a,b,c", False) == [("LY", "a", False), ("NX", "b", False), ("MQ", "c", False)]
    assert targets("LY", "a", False) == [("LY", "a", False)]
    assert targets("LY,NX", "a", False) == [("LY", "a", True), ("NX", "a", True)]
    assert targets("LY,NX", "", True) == [("LY", "", False), ("NX", "", False)]
    with pytest.raises(ValueError, match="one per tenant"):
        targets("LY,NX,MQ", "a,b", False)
    with pytest.raises(ValueError, match="more than once"):
        targets("LY,LY", "a,b", False)


def test_shared_spreadsheet_uses_one_tab_per_company():
    rows = [["指標", "數值"], ["公司", "聆悅客服管理"]]
    assert tab_name(rows, True) == "主管週報_聆悅客服管理"
    assert tab_name(rows, False) == "主管週報"
