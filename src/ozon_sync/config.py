"""Configuration validation without logging secrets."""

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class Settings:
    ozon_client_id: str
    ozon_api_key: str
    google_spreadsheet_id: str
    google_service_account_json: str
    google_raw_sheet: str = "ozon_raw"


def load_settings(environ=None) -> Settings:
    env = os.environ if environ is None else environ
    keys = (
        "OZON_CLIENT_ID",
        "OZON_API_KEY",
        "GOOGLE_SPREADSHEET_ID",
        "GOOGLE_SERVICE_ACCOUNT_JSON",
    )
    missing = [key for key in keys if not env.get(key)]
    if missing:
        raise ValueError("Missing configuration: " + ", ".join(missing))
    raw_sheet = env.get("GOOGLE_RAW_SHEET", "ozon_raw").strip()
    if not raw_sheet or raw_sheet == "по дням Ozon":
        raise ValueError("Raw import must use a separate non-report sheet")
    return Settings(
        ozon_client_id=env["OZON_CLIENT_ID"],
        ozon_api_key=env["OZON_API_KEY"],
        google_spreadsheet_id=env["GOOGLE_SPREADSHEET_ID"],
        google_service_account_json=env["GOOGLE_SERVICE_ACCOUNT_JSON"],
        google_raw_sheet=raw_sheet,
    )
