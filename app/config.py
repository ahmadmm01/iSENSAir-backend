import os
from pathlib import Path
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND_DIR / ".env.local")


class Settings:
    DATA_SOURCE = os.getenv("ISENSAIR_DATA_SOURCE", "sftp").strip().lower()
    VNET_ALIAS = os.getenv("VNET_ALIAS")
    VNET_PASSWORD = os.getenv("VNET_PASSWORD")
    VNET_CREDENTIALS_FILE = os.getenv("VNET_CREDENTIALS_FILE")
    VNET_QUOTA_FILE = os.getenv("VNET_QUOTA_FILE", ".vnet-quota.sqlite3")
    VNET_DAILY_LIMIT = os.getenv("VNET_DAILY_LIMIT", "300")
    VNET_MONTHLY_LIMIT = os.getenv("VNET_MONTHLY_LIMIT", "9000")
    SFTP_HOST = os.getenv("SFTP_HOST")
    SFTP_PORT = int(os.getenv("SFTP_PORT", 22))
    SFTP_USERNAME = os.getenv("SFTP_USERNAME")
    SFTP_PASSWORD = os.getenv("SFTP_PASSWORD")

    # Konfigurasi lokasi
    LOCATIONS = {
        "semantan": {
            "path": "/root/BKSA_Semantan/Data Logger",
            "prefix": "SemantanDataLogger_",
        },
        "kechau": {
            "path": "/root/BKSA_Kechau/Data Logger",
            "prefix": "KechauDataLogger_"},
        "bilut": {
            "path": "/root/BKSA_Bilut/Data Logger",
            "prefix": "BilutDataLogger_"
        },
        "telum": {
            # "path": "/root/BKSA_Telum/Data Logger",
            # "prefix": "TelumDataLogger_"
            "path": "/root/BKSA_Semantan/Data Logger",
            "prefix": "SemantanDataLogger_",
        }
    }


settings = Settings()
