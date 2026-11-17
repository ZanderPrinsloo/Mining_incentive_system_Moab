"""Logging setup: console + rotating file (logs/moab.log), as in Pakisa / Tshepong."""
from __future__ import annotations

import logging
import logging.handlers

from config.settings import ROOT_DIR, settings

_loggers: dict = {}


def get_logger(name: str) -> logging.Logger:
    if name in _loggers:
        return _loggers[name]
    cfg = settings.logging
    log_dir = ROOT_DIR / cfg.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(getattr(logging, cfg.level.upper(), logging.INFO))
    if not logger.handlers:
        fmt = logging.Formatter(cfg.format)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        logger.addHandler(sh)
        fh = logging.handlers.RotatingFileHandler(log_dir / "moab.log", maxBytes=cfg.max_bytes,
                                                  backupCount=cfg.backup_count, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    logger.propagate = False
    _loggers[name] = logger
    return logger
