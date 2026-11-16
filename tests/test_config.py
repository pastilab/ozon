import pytest

from ozon_sync.config import load_settings


ENV = {
    "OZON_CLIENT_ID": "example-client",
    "OZON_API_KEY": "example-key",
    "GOOGLE_SPREADSHEET_ID": "example-sheet",
    "GOOGLE_SERVICE_ACCOUNT_JSON": '{"type":"service_account"}',
}


def test_settings_load_with_separate_sheet():
    settings = load_settings(ENV)
    assert settings.google_raw_sheet == "ozon_raw"


def test_missing_secrets_report_names_not_values():
    with pytest.raises(ValueError, match="OZON_API_KEY"):
        load_settings({"OZON_CLIENT_ID": "private-secret"})
    

def test_report_sheet_cannot_be_raw_destination():
    with pytest.raises(ValueError, match="separate"):
        load_settings({**ENV, "GOOGLE_RAW_SHEET": "по дням Ozon"})
