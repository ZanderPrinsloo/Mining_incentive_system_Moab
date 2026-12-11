"""
settings.py
-----------
Central configuration loader for the Moab Khotsong Stoping Bonus Dashboard (same layout as Pakisa / Tshepong).
Reads config/config.yaml and exposes typed dataclasses. Environment variables override any YAML value.

.env: on import this module loads <repo root>/.env (if present) into the process environment via python-dotenv.
Real OS / service-level environment variables always win (load_dotenv's default override=False); .env is only a
convenience for values nobody has set another way. See .env.example.

Database variables (same names as Pakisa / Tshepong):
    DB_SERVER, DB_DATABASE, DB_DRIVER, DB_USERNAME, DB_PASSWORD
    DB_TRUSTED         1 = Windows authentication, 0 = SQL login (default: Windows unless DB_USERNAME is set)
    DB_TRUST_CERT      1 = add TrustServerCertificate=yes (default from config.yaml)
Web variables: WEB_HOST, WEB_PORT, WEB_DEBUG.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote_plus

import yaml
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
ROOT = ROOT_DIR
CONFIG_PATH = ROOT_DIR / "config" / "config.yaml"

load_dotenv(ROOT_DIR / ".env")


def _env_bool(name: str, default: Optional[bool]) -> Optional[bool]:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "y", "on")


@dataclass
class DatabaseSettings:
    server: str = "localhost"
    database: str = "STPTM15000"
    username: str = ""
    password: str = ""
    use_windows_auth: bool = True
    trust_server_certificate: bool = True
    driver: str = "ODBC Driver 17 for SQL Server"
    connection_timeout: int = 30
    command_timeout: int = 120
    pool_size: int = 5
    retry_attempts: int = 3
    retry_delay_seconds: int = 5

    # Effective values: environment variables win over config.yaml (read when used, so a service-level
    # variable set after import is still honoured).
    @property
    def eff_server(self) -> str:
        return os.getenv("DB_SERVER", self.server)

    @property
    def eff_database(self) -> str:
        return os.getenv("DB_DATABASE", self.database)

    @property
    def eff_driver(self) -> str:
        return os.getenv("DB_DRIVER", self.driver)

    @property
    def eff_username(self) -> str:
        return os.getenv("DB_USERNAME", self.username)

    @property
    def eff_password(self) -> str:
        return os.getenv("DB_PASSWORD", self.password)

    @property
    def eff_trust_cert(self) -> bool:
        return bool(_env_bool("DB_TRUST_CERT", self.trust_server_certificate))

    @property
    def eff_windows_auth(self) -> bool:
        """DB_TRUSTED decides when set; otherwise a DB_USERNAME means SQL login, else config.yaml."""
        explicit = _env_bool("DB_TRUSTED", None)
        if explicit is not None:
            return explicit
        if os.getenv("DB_USERNAME"):
            return False
        return self.use_windows_auth

    def build_connection_string(self) -> str:
        parts = [
            f"DRIVER={{{self.eff_driver}}}",
            f"SERVER={self.eff_server}",
            f"DATABASE={self.eff_database}",
        ]
        if self.eff_windows_auth:
            parts.append("Trusted_Connection=yes")
        else:
            parts += [f"UID={self.eff_username}", f"PWD={self.eff_password}"]
        if self.eff_trust_cert:
            parts.append("TrustServerCertificate=yes")
        parts.append(f"Connection Timeout={self.connection_timeout}")
        return ";".join(parts) + ";"

    def sqlalchemy_url(self) -> str:
        return "mssql+pyodbc:///?odbc_connect=" + quote_plus(self.build_connection_string())


@dataclass
class WebSettings:
    host: str = "127.0.0.1"
    port: int = 5004
    debug: bool = False


@dataclass
class LoggingSettings:
    level: str = "INFO"
    log_dir: str = "logs"
    max_bytes: int = 10_485_760
    backup_count: int = 5
    format: str = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"


@dataclass
class ScopeSettings:
    gang_types: List[str] = field(default_factory=list)


@dataclass
class AppSettings:
    database: DatabaseSettings = field(default_factory=DatabaseSettings)
    web: WebSettings = field(default_factory=WebSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    scope: ScopeSettings = field(default_factory=ScopeSettings)


def load_settings(config_path: Optional[Path] = None) -> AppSettings:
    path = config_path or CONFIG_PATH
    raw: dict = {}
    if path.exists():
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
    scope = raw.get("scope", {}) or {}
    settings = AppSettings(
        database=DatabaseSettings(**(raw.get("database") or {})),
        web=WebSettings(**(raw.get("web") or {})),
        logging=LoggingSettings(**(raw.get("logging") or {})),
        scope=ScopeSettings(gang_types=[str(t).strip().upper() for t in (scope.get("gang_types") or [])]),
    )
    Path(ROOT_DIR / settings.logging.log_dir).mkdir(parents=True, exist_ok=True)
    return settings


settings: AppSettings = load_settings()

# ---- module-level names used by the web code (web/queries.py, web/audit.py, scripts/) -----------
_db = settings.database
DB_SERVER = _db.eff_server
DB_NAME = _db.eff_database
SCOPE_GANG_TYPES = list(settings.scope.gang_types)
WEB_HOST = os.getenv("WEB_HOST", settings.web.host)
WEB_PORT = int(os.getenv("WEB_PORT", settings.web.port))
WEB_DEBUG = bool(_env_bool("WEB_DEBUG", settings.web.debug))


def describe() -> str:
    """The effective database settings for the log (never the password)."""
    auth = "Windows authentication" if _db.eff_windows_auth else f"SQL login {_db.eff_username!r}"
    return f"database {_db.eff_database!r} on {_db.eff_server!r}, {auth}, driver {_db.eff_driver!r}"


def db_configured() -> bool:
    return bool(_db.eff_server and _db.eff_database)


def odbc_connection_string() -> str:
    return _db.build_connection_string()


def sqlalchemy_url() -> str:
    return _db.sqlalchemy_url()
