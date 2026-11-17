"""Layered configuration: config/config.yaml (committed defaults) -> .env (local overrides).

Any key in config.yaml can be overridden by an environment variable, typically set in
a gitignored .env file at the project root. Only .env differs between machines.
"""
import os
from pathlib import Path
from urllib.parse import quote_plus

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "config.yaml"

load_dotenv(ROOT / ".env")

with open(CONFIG_PATH, encoding="utf-8") as fh:
    _yaml = yaml.safe_load(fh) or {}

_db = _yaml.get("database", {})
_web = _yaml.get("web", {})
_scope = _yaml.get("scope", {})


def _env_bool(name, default):
    val = os.getenv(name)
    if val is None:
        return bool(default)
    return val.strip().lower() in ("1", "true", "yes", "y", "on")


DB_SERVER = os.getenv("DB_SERVER", _db.get("server", ""))
DB_NAME = os.getenv("DB_NAME", _db.get("name", ""))
DB_DRIVER = os.getenv("DB_DRIVER", _db.get("driver", "ODBC Driver 17 for SQL Server"))
DB_TRUSTED = _env_bool("DB_TRUSTED", _db.get("trusted_connection", True))
DB_USER = os.getenv("DB_USER", _db.get("username", ""))
DB_PASSWORD = os.getenv("DB_PASSWORD", _db.get("password", ""))
DB_TRUST_CERT = _env_bool("DB_TRUST_CERT", _db.get("trust_server_certificate", True))

SCOPE_GANG_TYPES = [t.strip().upper() for t in (_scope.get("gang_types") or [])]

WEB_HOST = os.getenv("WEB_HOST", _web.get("host", "127.0.0.1"))
WEB_PORT = int(os.getenv("WEB_PORT", _web.get("port", 5000)))
WEB_DEBUG = _env_bool("WEB_DEBUG", _web.get("debug", True))


def db_configured():
    return bool(DB_SERVER and DB_NAME)


def odbc_connection_string():
    parts = [
        f"DRIVER={{{DB_DRIVER}}}",
        f"SERVER={DB_SERVER}",
        f"DATABASE={DB_NAME}",
    ]
    if DB_TRUSTED:
        parts.append("Trusted_Connection=yes")
    else:
        parts += [f"UID={DB_USER}", f"PWD={DB_PASSWORD}"]
    if DB_TRUST_CERT:
        parts.append("TrustServerCertificate=yes")
    return ";".join(parts) + ";"


def sqlalchemy_url():
    return "mssql+pyodbc:///?odbc_connect=" + quote_plus(odbc_connection_string())
