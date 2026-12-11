"""All SQL lives here. Each function returns plain dicts/lists for the Flask routes.

Moab Khotsong (STPTM15000, business unit MA, policy MA_202507_STPTEAM_REV 04). The MIS only reads what the
iCalc Bonus Incentive System calculated; nothing is recalculated here.

Verified data rules (see docs/data_model.md; re-check with scripts/verify_*.py):
- Every rand figure comes from PAYROLL. A period's earned bonus = gross sends + same-period
  corrections; RECOVERY rows withhold an *earlier* period's overpayment and are reported apart.
- Stope team money = PAYROLL rows with TABLENAME = PARTICIPANTSEARN: KA (stope team bonus = break +
  sweepings - AWOP + penalty), 52 (crew face advance bonus), HM (top-up bonus) = production; 71 = safety
  (incl. the safety representative bonus). MinersEarn (TABLENAME = MINERSEARN, the stoping miners' own scheme) is
  excluded from every total; its sum is shown as a note only, as at the other Harmony mines.
- m²: PRODUCTIONEARN<P> holds one row per section + workplace (a survey import is sometimes loaded twice:
  identical rows) -> MAX per section + workplace, exactly as iCalc reads it.
  Actual m² = WPTOTALM2 (stope + ledge m² from survey); WPTOTALM2ADJ = WPTOTALM2 x WPADJUSTMENTRATE.
- GANGLINKEARN<P> per-row values repeat per workplace -> use the gang-level GANG* columns once per gang.
- PARTICIPANTSEARN<P> is the calc-engine snapshot (equal to payroll to the cent in most months);
  used for the bonus component split, outcomes, labour and to detect partial periods.
- The current calculation layout (all component columns) starts in 202010; earlier months are not shown.
"""
import hashlib
import json
import math
import os
import pickle
import re
import statistics
import threading
import time
from collections import defaultdict
from pathlib import Path

from sqlalchemy import create_engine, text

from config import settings

_engine = None

# PAYROLL earnings code -> (participant group, component). Only TABLENAME = PARTICIPANTSEARN rows are read.
CODES = {
    "KA": ("team", "production"),     # stope team bonus: break + sweepings - AWOP + penalty form
    "52": ("team", "production"),     # crew face advance bonus
    "HM": ("team", "production"),     # top-up bonus
    "71": ("team", "safety"),         # safety bonus (incl. safety representative bonus)
}
PAY_TABLE = "PARTICIPANTSEARN"
# Gang types this program analyses (config.yaml scope.gang_types); everything else is excluded.
SCOPE = set(settings.SCOPE_GANG_TYPES)
BREAKING = "BREAKNET"          # breaking gang (direct)
CLEANING = "CLEANNET"          # cleaning gang (direct)
# PARTICIPANTSEARN gives a gang that is not in GANGLINKEARN the default type ANCILLARY; those paid gangs are the
# section-linked in-direct participants, which SECTIONLINKINGEARN calls EQUIPPING. Shown as EQUIPPING (user decision).
TYPE_ALIASES = {"ANCILLARY": "EQUIPPING"}
UNMAPPED = "UNMAPPED"
FIRST_PERIOD = "202010"   # first month with every component column (FA, top-up, SHIFTSWORKED)
PARTIAL_THRESHOLD = 0.9   # payroll earned / calc below this -> period still being paid
LATEST_TTL = 600          # seconds; the newest periods are still receiving payroll sends
CALC_BONUS = ("EMPLOYEESTOPETEAMBONUS", "EMPLOYEEFINALFACEADBONUS", "EMPLOYEEFINALTOPUPBONUS", "EMPLOYEEFINALSAFETYBONUS")


def get_engine():
    global _engine
    if _engine is None:
        if not settings.db_configured():
            raise RuntimeError("Database not configured: set DB_SERVER and DB_NAME in .env")
        _engine = create_engine(settings.sqlalchemy_url(), pool_pre_ping=True, future=True)
    return _engine


def rows(sql, **params):
    with get_engine().connect() as conn:
        result = conn.execute(text(sql), params)
        return [dict(r._mapping) for r in result]


def health():
    if not settings.db_configured():
        return {"ok": False, "server": settings.DB_SERVER, "database": None,
                "error": "DB_NAME not set"}
    try:
        info = rows("SELECT @@SERVERNAME AS server_name, DB_NAME() AS database_name")[0]
        return {"ok": True, **info}
    except Exception as exc:  # surfaced on the page, not swallowed
        return {"ok": False, "server": settings.DB_SERVER, "database": settings.DB_NAME,
                "error": str(exc)}


# ---------------------------------------------------------------- periods & cache

_cache = {}
_cache_lock = threading.Lock()


_refreshing = set()


def _cached(key, fn, ttl=None):
    """Value of fn(), kept for ttl seconds. Once it is older than that the old value is still returned straight
    away and refreshed in the background, so no click waits on a slow query every few minutes."""
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and (ttl is None or now - hit[0] < ttl):
            return hit[1]
        if hit:                                   # stale: serve it, refresh once in the background
            if key not in _refreshing:
                _refreshing.add(key)

                def refresh():
                    try:
                        value = fn()
                        with _cache_lock:
                            _cache[key] = (time.time(), value)
                    except Exception:
                        with _cache_lock:
                            _cache[key] = (time.time(), hit[1])   # keep the old value, retry after the next ttl
                    finally:
                        with _cache_lock:
                            _refreshing.discard(key)
                threading.Thread(target=refresh, daemon=True).start()
            return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def clear_cache():
    """Forget everything, in memory and on disk (the "Reload data" button)."""
    global _fp_value
    with _cache_lock:
        _cache.clear()
        _labour_cache.clear()
        _shift_cache.clear()
        _mem_facts.clear()
        _fp_value = None
    for f in list(CACHE_DIR.glob("facts_*.pkl")) + list(CACHE_DIR.glob("shifts_*.pkl")):
        try:
            f.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- disk cache of period facts
#
# Each period's facts are kept in data/cache/facts_<period>.pkl and reloaded from SQL only when
# its fingerprint changes:
#   - this file's code (any change to the query logic invalidates every period)
#   - PAYROLL for the period: row count, total, latest send date (new sends / corrections)
#   - row counts of the period's snapshot tables (re-imports / recalculations), MinersEarn excluded
#   - RATES and BONUSSHIFTS rows for the period

CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "cache"
CODE_VERSION = hashlib.sha1(Path(__file__).read_bytes()).hexdigest()[:12]
FINGERPRINT_TTL = 60          # seconds between fingerprint checks (one quick query)
_mem_facts = {}               # period -> (fingerprint, facts)
SNAPSHOTS = ("PARTICIPANTSEARN", "GANGLINKEARN", "PRODUCTIONEARN", "SECTIONLINKINGEARN")


def _fingerprints():
    def load():
        fp = defaultdict(list)
        for r in rows(f"""
            SELECT RTRIM(PERIOD) AS p, COUNT(*) AS n,
                   ROUND(SUM(TRY_CAST(EARNINGSVALUE AS float)), 2) AS total,
                   MAX(RTRIM(SENDDATE)) AS last_send
            FROM PAYROLL WHERE RTRIM(TABLENAME) = '{PAY_TABLE}' GROUP BY PERIOD"""):
            fp[r["p"]].append(("payroll", r["n"], r["total"], r["last_send"]))
        for r in rows("""
            SELECT t.name AS name, SUM(pt.rows) AS n
            FROM sys.tables t JOIN sys.partitions pt ON pt.object_id = t.object_id AND pt.index_id IN (0, 1)
            WHERE t.name LIKE '%EARN[0-9][0-9][0-9][0-9][0-9][0-9]'
            GROUP BY t.name"""):
            if r["name"][:-6].upper() in SNAPSHOTS:
                fp[r["name"][-6:]].append((r["name"][:-6].upper(), r["n"]))
        for r in rows("SELECT RTRIM(PERIOD) AS p, COUNT(*) AS n FROM RATES GROUP BY PERIOD"):
            fp[r["p"]].append(("RATES", r["n"]))
        for r in rows("SELECT RTRIM(PERIOD) AS p, COUNT(*) AS n FROM BONUSSHIFTS GROUP BY PERIOD"):
            fp[r["p"]].append(("BONUSSHIFTS", r["n"]))
        return {p: hashlib.sha1(repr((CODE_VERSION, sorted(v, key=repr))).encode()).hexdigest()
                for p, v in fp.items()}

    # Only the very first call waits for the query (~1 s). After that requests get the last
    # result straight away, and a stale result is refreshed in the background, one at a time,
    # so a click never waits on this check.
    global _fp_value, _fp_time, _fp_refreshing
    if _fp_value is None:
        with _fp_lock:
            if _fp_value is None:
                _fp_value, _fp_time = load(), time.time()
        return _fp_value
    if time.time() - _fp_time > FINGERPRINT_TTL and not _fp_refreshing:
        with _fp_lock:
            if not _fp_refreshing:
                _fp_refreshing = True

                def refresh():
                    global _fp_value, _fp_time, _fp_refreshing
                    try:
                        _fp_value, _fp_time = load(), time.time()
                    except Exception:
                        _fp_time = time.time()        # try again after the next TTL
                    finally:
                        _fp_refreshing = False
                threading.Thread(target=refresh, daemon=True).start()
    return _fp_value


_fp_value, _fp_time, _fp_refreshing = None, 0.0, False
_fp_lock = threading.Lock()


def _disk_load(p, fp):
    f = CACHE_DIR / f"facts_{p}.pkl"
    try:
        with open(f, "rb") as fh:
            stored = pickle.load(fh)
        if stored.get("fingerprint") == fp:
            return stored["facts"]
    except FileNotFoundError:
        pass
    except Exception:   # damaged file (e.g. two programs wrote it at once): drop it, it is rebuilt from SQL
        try:
            f.unlink()
        except OSError:
            pass
    return None


def _disk_save(p, fp, facts):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        # A temp name per process/thread, so two copies of the program can't write into the same file.
        tmp = CACHE_DIR / f"facts_{p}.pkl.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as fh:
            pickle.dump({"fingerprint": fp, "facts": facts}, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(CACHE_DIR / f"facts_{p}.pkl")
    except OSError:
        pass   # the cache is an optimisation only


def _period_ok(p):
    if not re.fullmatch(r"\d{6}", p or ""):
        raise ValueError(f"bad period {p!r}")
    return p


def periods():
    """Periods of the current calculation layout (202010+) with the participant, gang-link and production
    snapshot tables and at least one stope team payroll row, ascending."""
    def load():
        tables = {r["name"].upper() for r in rows(
            "SELECT name FROM sys.tables WHERE name LIKE '%EARN[0-9][0-9][0-9][0-9][0-9][0-9]'")}
        paid = {r["p"] for r in rows(
            f"SELECT DISTINCT RTRIM(PERIOD) AS p FROM PAYROLL WHERE RTRIM(TABLENAME) = '{PAY_TABLE}'")}
        need = ("PARTICIPANTSEARN", "PRODUCTIONEARN", "GANGLINKEARN")
        return sorted(p for p in paid if re.fullmatch(r"\d{6}", p) and p >= FIRST_PERIOD
                      and all(f"{t}{p}" in tables for t in need))
    return _cached("periods", load, ttl=LATEST_TTL)


def _ttl_for(p):
    recent = periods()[-2:]
    return LATEST_TTL if p in recent else None


# ---------------------------------------------------------------- per-period facts

def _f(v):
    return float(v) if v is not None else 0.0


def _flag(v):
    """Workplace indicator columns hold '1' / 'Y' for yes and 'N' / '0' / NULL for no."""
    return str(v or "").strip().upper() in ("1", "Y", "YES")


def _type(t):
    t = (t or "").strip().upper()
    return TYPE_ALIASES.get(t, t)


def _safety_rates(p):
    """Safety % per safety indicator (RATES 'SAFETY RATE', e.g. 0 = 1, D1 = 0.75, L1 = 0.5, LOL = 0) and the
    descriptions (RATES 'SAFETY IND DESCRIPTION') for the month."""
    out = {"rate": {}, "descr": {}, "gc_descr": {}}
    for r in rows("""SELECT RTRIM(RATE_TYPE) AS t, RTRIM(LOW_VALUE) AS lo, RTRIM(RATE) AS rate FROM RATES
                     WHERE RTRIM(PERIOD) = :p AND RTRIM(RATE_TYPE) IN ('SAFETY RATE', 'SAFETY IND DESCRIPTION',
                                                                      'GCONTROL IND DESCRIPTION')""", p=p):
        if r["t"] == "SAFETY RATE":
            try:
                out["rate"][r["lo"]] = float(r["rate"])
            except (TypeError, ValueError):
                pass
        elif r["t"] == "SAFETY IND DESCRIPTION":
            out["descr"][r["lo"]] = r["rate"]
        else:
            out["gc_descr"][r["lo"]] = r["rate"]
    return out


def _workplaces(p):
    """Survey m² per workplace and section (PRODUCTIONEARN<P>). A survey import is sometimes loaded twice
    (identical rows), so each value is the MAX per section + workplace, as iCalc itself reads it.
    WPTOTALM2 = stope + ledge m² (actual); WPTOTALM2ADJ = WPTOTALM2 x WPADJUSTMENTRATE (bonus m²)."""
    prod, link = f"PRODUCTIONEARN{p}", f"GANGLINKEARN{p}"
    linked = {r["wp"] for r in rows(f"SELECT DISTINCT RTRIM(WORKPLACE) AS wp FROM {link}")}
    out = []
    for r in rows(f"""
        SELECT RTRIM(SECTION) AS section, RTRIM(WORKPLACE) AS workplace,
               MAX({_txt(prod, 'CONTRACT')}) AS contract,
               MAX({_txt(prod, 'DESCRIPTION')}) AS name,
               MAX({_txt(prod, 'CREWNAME')}) AS crew_name,
               MAX({_num(prod, 'WPTOTALM2')}) AS m2,
               MAX({_num(prod, 'WPTOTALM2ADJ')}) AS adj_m2,
               MAX({_num(prod, 'WPADJUSTMENTRATE')}) AS adj_rate,
               MAX({_num(prod, 'WPFACEADVANCE')}) AS face_advance,
               MAX({_num(prod, 'WPFACELENGTH')}) AS face_length,
               MAX({_num(prod, 'WPSWEEPINGDISTANCE')}) AS sweepings,
               MAX({_txt(prod, 'WIDERAISE')}) AS wide_raise,
               MAX({_txt(prod, 'WPDIFFICULTYTYPE')}) AS difficulty,
               MAX({_num(prod, 'WPMAXCHANNELWIDTH')}) AS cw,
               MAX({_num(prod, 'WPMAXDIP')}) AS dip,
               MAX({_num(prod, 'WPMAXLEDGESQM')}) AS led,
               MAX({_num(prod, 'WPCHANNELWIDTHRATE')}) AS ch_rate,
               MAX({_num(prod, 'WPSTEEPSTOPERATE')}) AS st_rate,
               MAX({_num(prod, 'WPLEDGERATE')}) AS le_rate,
               MAX({_num(prod, 'WPDIFFICULTYRATE')}) AS diff_rate,
               MAX({_num(prod, 'WPWIDERAISERATE')}) AS wr_rate
        FROM {prod} GROUP BY RTRIM(SECTION), RTRIM(WORKPLACE)"""):
        r["linked"] = r["workplace"] in linked
        r["wr_raw"] = (r["wide_raise"] or "").strip()
        r["wide_raise"] = _flag(r["wide_raise"])
        if r["adj_m2"] is None:
            r["adj_m2"] = r["m2"]
        out.append(r)
    return out


def _load_period(p):
    _period_ok(p)
    link, part, slink = f"GANGLINKEARN{p}", f"PARTICIPANTSEARN{p}", f"SECTIONLINKINGEARN{p}"

    # Gang -> gang type. The month's gang-link snapshot first, then the month's section-link snapshot,
    # then the gang type on the month's participant rows (ANCILLARY shown as EQUIPPING), then the nearest month.
    gang_map = {}
    for r in rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(GANGTYPE)) AS gang_type
        FROM {part} WHERE RTRIM(GANGTYPE) NOT IN ('-', '') GROUP BY UPPER(RTRIM(GANG))"""):
        gang_map[r["gang"]] = _type(r["gang_type"])
    if _cols(slink):
        for r in rows(f"""
            SELECT UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(GANGTYPE)) AS gang_type
            FROM {slink} GROUP BY UPPER(RTRIM(GANG))"""):
            gang_map[r["gang"]] = _type(r["gang_type"])
    for r in rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(GANGTYPE)) AS gang_type
        FROM {link} GROUP BY UPPER(RTRIM(GANG))"""):
        gang_map[r["gang"]] = _type(r["gang_type"])
    history = _gang_type_history()

    def gang_type_of(gang):
        g = (gang or "").upper()
        return gang_map.get(g) or _nearest_type(history, g, p) or UNMAPPED

    # Stoping miners (TABLENAME = MINERSEARN): their own scheme, never part of any stope team total. Read only for the
    # "excluded" note, the same as at the other Harmony mines: every row of the month, corrections included,
    # recoveries (gang RECOVERY...) left out.
    miners = rows("""
        SELECT RTRIM(SECTION) AS section, SUM(TRY_CAST(EARNINGSVALUE AS float)) AS value
        FROM PAYROLL WHERE RTRIM(PERIOD) = :p AND RTRIM(TABLENAME) = 'MINERSEARN' AND GANG NOT LIKE 'RECOVERY%'
        GROUP BY RTRIM(SECTION)""", p=p)

    # Employee-level stope team payroll rows (TABLENAME = PARTICIPANTSEARN), aggregated after resolving gangs.
    raw = rows(f"""
        SELECT RTRIM(SECTION) AS section, RTRIM(GANG) AS gang, RTRIM(EARNINGSCODE) AS code,
               RTRIM(EMPLOYEE_NO) AS emp, RTRIM(EARNINGSSIGN) AS sign,
               SUM(TRY_CAST(EARNINGSVALUE AS float)) AS value
        FROM PAYROLL WHERE RTRIM(PERIOD) = :p AND RTRIM(TABLENAME) = '{PAY_TABLE}'
        GROUP BY SECTION, GANG, EARNINGSCODE, EMPLOYEE_NO, EARNINGSSIGN""", p=p)

    # Team corrections are booked on gang 'Dummy' under the section of the payment they reverse.
    # Keep that section and take the gang from the employee's gross send: same section + code first,
    # then looser.
    home = {}
    for r in sorted(raw, key=lambda r: -(r["value"] or 0)):
        if r["sign"] == "+" and r["gang"] != "Dummy" and not r["gang"].startswith("RECOVERY"):
            for key in ((r["emp"], r["section"], r["code"]), (r["emp"], r["section"], None),
                        (r["emp"], None, r["code"]), (r["emp"], None, None)):
                home.setdefault(key, r["gang"])

    # Recoveries are booked on gang 'RECOVERY<ref>'; attribute them to the employee's gang in
    # this period, else their most recent earlier gang, so they can be scoped like any other row.
    last_gang = _employee_last_gang()

    agg = defaultdict(lambda: {"value": 0.0, "emps": set()})
    gang_emps = defaultdict(set)
    emp_paid = defaultdict(lambda: {"production": 0.0, "safety": 0.0, "section": None})
    for r in raw:
        group, component = CODES.get(r["code"], ("other", "other"))
        section, gang = r["section"], r["gang"]
        kind = ("recovery" if gang.startswith("RECOVERY")
                else "gross" if r["sign"] == "+" else "correction")
        if gang == "Dummy" or kind == "recovery":
            gang = next((home[k] for k in ((r["emp"], section, r["code"]),
                                           (r["emp"], section, None),
                                           (r["emp"], None, r["code"]),
                                           (r["emp"], None, None)) if k in home),
                        _last_gang_before(last_gang, r["emp"], p) or gang)
        gang = gang.upper()
        gang_type = gang_type_of(gang)
        if kind == "gross":
            gang_emps[(section, gang)].add(r["emp"])
        a = agg[(section, gang, r["code"], kind, group, component, gang_type)]
        a["value"] += r["value"] or 0.0
        a["emps"].add(r["emp"])
        if kind != "recovery" and group == "team" and component in ("production", "safety"):
            ep = emp_paid[(r["emp"], gang)]
            ep[component] += r["value"] or 0.0
            ep["section"] = ep["section"] or section

    payroll = [{"section": k[0], "gang": k[1], "code": k[2], "kind": k[3], "group": k[4],
                "component": k[5], "gang_type": k[6], "value": v["value"],
                "employees": len(v["emps"])} for k, v in agg.items()]
    employees = [{"section": k[0], "gang": k[1], "n": len(v)} for k, v in gang_emps.items()]

    workplaces = _workplaces(p)
    srates = _safety_rates(p)

    gangs = rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(SECTION)) AS section,
               MAX(RTRIM(GANGTYPE)) AS gang_type, MAX({_txt(link, 'CREW')}) AS crew,
               COUNT(DISTINCT RTRIM(WORKPLACE)) AS n_workplaces,
               MAX({_num(link, 'GANGTOTALSQM')}) AS m2,
               MAX({_num(link, 'GANGTOTALSQM_ADJ')}) AS adj_m2,
               MAX({_num(link, 'CREWTOTALSQM')}) AS crew_m2,
               MAX({_num(link, 'WORKPLACEEFFICIENCY')}) AS m2_per_man,
               MAX({_num(link, 'GANGSHIFTS')}) AS gang_shifts,
               MAX({_num(link, 'CREWSHIFTS')}) AS crew_shifts,
               MAX({_num(link, 'MONTHSHIFTS')}) AS month_shifts,
               MAX({_num(link, 'GANGFACEADVANCE')}) AS face_advance,
               MAX({_num(link, 'GANGFACELENGTH')}) AS face_length,
               MAX({_num(link, 'GANGADJUSTMENTRATE')}) AS area_factor,
               MAX({_txt(link, 'GANGRATETYPE')}) AS rate_type,
               MAX({_num(link, 'WPMININGCONDITIONRATE')}) AS cond_rate,
               MAX({_num(link, 'WPADJUSTMENTRATE')}) AS wp_adj_rate,
               MAX({_num(link, 'WPCHANNELWIDTHRATE')}) AS channel_rate,
               MAX({_num(link, 'WPSTEEPSTOPERATE')}) AS steep_rate,
               MAX({_num(link, 'WPLEDGERATE')}) AS ledge_rate,
               MAX({_num(link, 'GANGSWEEPINGS')}) AS sweep_dist,
               MAX({_num(link, 'GANGSWEEPINGSFACTOR')}) AS sweep_factor,
               MAX({_txt(link, 'SAFETYIND')}) AS safety_ind,
               MAX({_txt(link, 'CREWSAFETYIND')}) AS crew_safety_ind,
               MAX({_txt(link, 'GCONTROLIND')}) AS gc_ind,
               MAX({_num(link, 'GANGSAFETYPERC')}) AS safety_pct,
               MAX({_num(link, 'GANGPREFABONUS')}) AS fa_rate,
               MAX({_txt(link, 'GANGTOPUPRATETYPE')}) AS topup_type,
               MAX({_num(link, 'GANGTOPUPBONUS1')}) AS topup_rate,
               MAX({_num(link, 'GANGBREAKBONUS')}) AS break_rate,
               MAX({_num(link, 'GANGFINALBREAKBONUS')}) AS gang_break,
               MAX({_num(link, 'GANGFINALSWEEPINGSBONUS')}) AS gang_sweepings,
               MAX({_num(link, 'GANGFINALSAFETYBONUS')}) AS gang_safety,
               MAX({_num(link, 'GANGFINALFABONUS')}) AS gang_fa,
               MAX({_num(link, 'GANGFINALTOPUPBONUS')}) AS gang_topup
        FROM {link} GROUP BY UPPER(RTRIM(GANG))""")
    # SQL Server (and so iCalc) compares crew names case-insensitively ('Section81HungryLionsMShift' on the
    # cleaning gang = 'Section81HungryLionsMshift' on the breaking gang): one spelling per crew, the breaking gang's.
    canon = {}
    for g in sorted(gangs, key=lambda g: (_type(g["gang_type"]) != BREAKING, g["gang"])):
        if g["crew"]:
            g["crew"] = canon.setdefault((g["section"], g["crew"].upper()), g["crew"])
    for g in gangs:
        g["gang_type"] = _type(g["gang_type"])
        g["safety_ind"] = (g["safety_ind"] or "0").strip() or "0"
        g["crew_safety_ind"] = (g["crew_safety_ind"] or "0").strip() or "0"
        g["gc_ind"] = (g["gc_ind"] or "").strip() or None
        if g["safety_pct"] is None:   # older months: the % the system gives the gang's safety indicator
            g["safety_pct"] = srates["rate"].get(g["safety_ind"])
        g["safety_descr"] = srates["descr"].get(g["safety_ind"])
        g["gc_descr"] = srates["gc_descr"].get(g["gc_ind"] or "0") if g["gc_ind"] else None
        g["labour"] = (g["gang_shifts"] / g["month_shifts"]) if g["gang_shifts"] is not None and g["month_shifts"] else None

    gang_workplaces = rows(f"""
        SELECT UPPER(RTRIM(GANG)) AS gang, RTRIM(WORKPLACE) AS workplace,
               MAX({_txt(link, 'WORKPLACE_NAME')}) AS name,
               MAX({_num(link, 'WORKPLACETOTALSQM')}) AS m2,
               MAX({_num(link, 'WORKPLACETOTALSQM_ADJ')}) AS adj_m2,
               MAX({_num(link, 'WPFACEADVANCE')}) AS face_advance,
               MAX({_num(link, 'WPSWEEPINGS')}) AS sweepings,
               MAX({_txt(link, 'WPRATETYPE')}) AS rate_type,
               MAX({_num(link, 'WORKPLACEEFFICIENCY')}) AS eff,
               MAX({_num(link, 'WPMININGCONDITIONRATE')}) AS cond
        FROM {link} GROUP BY UPPER(RTRIM(GANG)), RTRIM(WORKPLACE)""")

    # Calc engine: one row per employee x gang x section; the bonus parts sit on the home row.
    nz = " OR ".join(f"{_num0(part, c)} <> 0" for c in CALC_BONUS + ("EMPLOYEEBREAKBONUS",))
    people = rows(f"""
        SELECT RTRIM(EMPLOYEE_NO) AS emp, RTRIM(SECTION) AS section, UPPER(RTRIM(GANG)) AS gang,
               RTRIM(GANGTYPE) AS gang_type, {_txt(part, 'WAGECODE')} AS wagecode,
               {_txt(part, 'WAGE_DESCRIPTION')} AS wage_descr, {_num0(part, 'SHIFTSWORKED')} AS paid_shifts,
               {_num0(part, 'EMPLOYEEBREAKBONUS')} AS breaking,
               {_num0(part, 'EMPLOYEESWEEPINGBONUS')} AS sweepings,
               {_num0(part, 'EMPLOYEEFACEADBONUS')} AS face_advance,
               {_num0(part, 'EMPLOYEETOPUPBONUS')} AS topup,
               {_num0(part, 'EMPLOYEEAWOPPENALTY')} AS awop_prod,
               {_num0(part, 'EMPLOYEEFACEADAWOPPENALTY')} AS awop_fa,
               {_num0(part, 'EMPLOYEETOPUPAWOPPENALTY')} AS awop_topup,
               {_num0(part, 'EMPLOYEESAFETYAWOPPENALTY')} AS awop_safety,
               {_num0(part, 'EMPLOYEEPENALTY')} AS penalty,
               {_num0(part, 'EMPLOYEESTOPETEAMBONUS')} AS ka,
               {_num0(part, 'EMPLOYEEFINALFACEADBONUS')} AS fa_final,
               {_num0(part, 'EMPLOYEEFINALTOPUPBONUS')} AS topup_final,
               {_num0(part, 'EMPLOYEESAFETYBONUS')} AS safety_base,
               {_num0(part, 'EMPLOYEESAFETYREPBONUS')} AS safety_rep,
               {_num0(part, 'EMPLOYEEFINALSAFETYBONUS')} AS safety,
               {_num0(part, 'EMPLOYEEAWOPPERCENTAGE')} AS awop_pct,
               {_num(part, 'EMPLOYEETLRATE')} AS tl_rate,
               {_num(part, 'EMPLOYEEDESIGNATIONRATE')} AS designation_rate,
               {_txt(part, 'SAFETYREP_IND')} AS rep_ind,
               {_txt(part, 'EMPLOYEEPENALTYIND')} AS penalty_ind,
               {_num0(part, 'AWOP_SHIFTS')} AS awop_shifts,
               RTRIM(GANGTYPE) AS gang_type_raw
        FROM {part}
        WHERE {nz}""")
    for person in people:
        person["gang_type"] = _type(person["gang_type"])
        person["awop"] = person["awop_prod"] + person["awop_fa"] + person["awop_topup"]
        person["production"] = person["ka"] + person["fa_final"] + person["topup_final"]
        person["rep_ind"] = (person["rep_ind"] or "0").strip()

    comp_team = defaultdict(lambda: dict.fromkeys(COMP_KEYS, 0.0))
    for person in people:
        c = comp_team[(person["section"], person["gang"])]
        for k in COMP_KEYS:
            c[k] += person[k]
    comp_team = [{"section": k[0], "gang": k[1], **v} for k, v in comp_team.items()]

    calc_total = rows(f"""SELECT SUM({' + '.join(_num0(part, c) for c in CALC_BONUS)}) AS total
                          FROM {part}""")[0]["total"] or 0.0
    earned = sum(r["value"] for r in payroll if r["kind"] != "recovery")

    return {
        "period": p,
        "payroll": payroll,
        "miners": miners,
        "employees": employees,
        "workplaces": workplaces,
        "gangs": gangs,
        "gang_workplaces": gang_workplaces,
        "gang_types": {g: gang_type_of(g) for g in {r["gang"] for r in payroll} | set(gang_map)},
        "comp_team": comp_team,
        "people": people,
        "emp_paid": {f"{k[0]}|{k[1]}": v for k, v in emp_paid.items()},
        "calc_total": calc_total,
        "partial": calc_total > 0 and earned / calc_total < PARTIAL_THRESHOLD,
        "paid_ratio": earned / calc_total if calc_total else None,
    }


# Calc-engine parts of the stope team bonus (verified on every record, 202010+):
#   KA (stope team) = breaking + sweepings + AWOP penalty + penalty form
#   52 (face advance) = face advance + its AWOP penalty;   HM (top-up) = top-up + its AWOP penalty
#   production = KA + 52 + HM = breaking + sweepings + face_advance + topup + awop + penalty
#   safety (71) = safety + safety representative bonus + safety AWOP penalty
COMP_KEYS = ("breaking", "sweepings", "face_advance", "topup", "awop", "penalty", "production", "safety", "safety_rep")
CALC_PARTS = ("breaking", "sweepings", "face_advance", "topup", "awop", "penalty", "safety")


def _employee_last_gang():
    """employee -> [(period, gang)] of gross sends, ascending, for attributing recoveries."""
    def load():
        out = defaultdict(list)
        for r in rows(f"""
            SELECT RTRIM(EMPLOYEE_NO) AS emp, RTRIM(PERIOD) AS p, MAX(RTRIM(GANG)) AS gang
            FROM PAYROLL
            WHERE RTRIM(EARNINGSSIGN) = '+' AND GANG NOT LIKE 'RECOVERY%'
              AND RTRIM(GANG) <> 'Dummy' AND RTRIM(TABLENAME) = '{PAY_TABLE}'
            GROUP BY EMPLOYEE_NO, PERIOD ORDER BY PERIOD"""):
            out[r["emp"]].append((r["p"], r["gang"]))
        return dict(out)
    return _cached("employee_last_gang", load, ttl=LATEST_TTL)


def _last_gang_before(history, emp, p):
    gang = None
    for period, g in history.get(emp, []):
        if period >= p:
            break
        gang = g
    return gang


def _month_idx(p):
    return int(p[:4]) * 12 + int(p[4:]) - 1


def _nearest_type(history, gang, p):
    """Gang's type in the nearest month that records it (ties go to the later month)."""
    known = history["by_gang"].get(gang)
    if not known:
        return None
    target = _month_idx(p)
    best = min(known, key=lambda q: (abs(_month_idx(q) - target), -_month_idx(q)))
    return known[best]


def _gang_type_history():
    """Every gang's type in every month's gang-link and section-link snapshots."""
    def load():
        out = {"by_gang": defaultdict(dict)}
        ps = periods()
        tables = {r["name"].upper() for r in rows("SELECT name FROM sys.tables WHERE name LIKE 'SECTIONLINKINGEARN2%'")}
        for i in range(0, len(ps), 24):
            parts = []
            for q in ps[i:i + 24]:
                if f"SECTIONLINKINGEARN{q}" in tables:
                    parts.append(f"SELECT '{q}' AS p, 2 AS prio, UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(GANGTYPE)) AS gang_type "
                                 f"FROM SECTIONLINKINGEARN{q} GROUP BY UPPER(RTRIM(GANG))")
                parts.append(f"SELECT '{q}' AS p, 1 AS prio, UPPER(RTRIM(GANG)) AS gang, MAX(RTRIM(GANGTYPE)) AS gang_type "
                             f"FROM GANGLINKEARN{q} GROUP BY UPPER(RTRIM(GANG))")
            for r in sorted(rows(" UNION ALL ".join(parts)), key=lambda r: -r["prio"]):
                out["by_gang"][r["gang"]][r["p"]] = _type(r["gang_type"])   # gang link (prio 1) wins
        return out
    return _cached("gang_type_history", load, ttl=LATEST_TTL)


def _cols(table):
    return _cached(("cols", table), lambda: {r["name"].upper() for r in rows(
        "SELECT name FROM sys.columns WHERE object_id = OBJECT_ID(:t)", t=table)})


def _num(table, col):
    return f"TRY_CAST({col} AS float)" if col in _cols(table) else "CAST(NULL AS float)"


def _num0(table, col):
    return f"ISNULL(TRY_CAST({col} AS float), 0)" if col in _cols(table) else "0"


def _txt(table, col):
    return f"RTRIM({col})" if col in _cols(table) else "CAST(NULL AS varchar(1))"


def period_facts(p):
    fp = _fingerprints().get(p, "none")
    hit = _mem_facts.get(p)
    if hit and hit[0] == fp:
        return hit[1]
    facts = _disk_load(p, fp)
    if facts is None:
        facts = _load_period(p)
        _disk_save(p, fp, facts)
    _mem_facts[p] = (fp, facts)
    return facts


# ---------------------------------------------------------------- filters

class Filters:
    def __init__(self, start=None, end=None, sections=None, gang_types=None):
        ps = periods()
        self.all_periods = ps
        self.end = end if end in ps else ps[-1]
        self.start = start if start in ps and start <= self.end else self.end
        self.periods = [p for p in ps if self.start <= p <= self.end]
        self.sections = set(sections or [])
        self.gang_types = set(gang_types or [])

    @classmethod
    def from_args(cls, args):
        def multi(name):
            vals = []
            for v in args.getlist(name):
                vals += [x for x in v.split(",") if x]
            return vals
        return cls(args.get("start"), args.get("end"), multi("section"), multi("gang_type"))

    def previous(self):
        """Same-length window immediately before this one (for period-over-period deltas)."""
        idx = self.all_periods.index(self.start)
        n = len(self.periods)
        if idx - n < 0:
            return None
        prev = self.all_periods[idx - n: idx]
        return Filters(prev[0], prev[-1], self.sections, self.gang_types)

    def sec_ok(self, s):
        return not self.sections or s in self.sections

    def type_ok(self, t):
        return t in SCOPE and (not self.gang_types or t in self.gang_types)


# ---------------------------------------------------------------- aggregation helpers

def _payroll_rows(f, p):
    """Payroll rows in scope (stope team crews) and matching the filters."""
    for r in period_facts(p)["payroll"]:
        if f.sec_ok(r["section"]) and f.type_ok(r["gang_type"]):
            yield r


def _period_summary(f, p):
    facts = period_facts(p)
    s = {"period": p, "partial": facts["partial"], "paid_ratio": facts["paid_ratio"],
         "production": 0.0, "safety": 0.0, "gross": 0.0, "corrections": 0.0, "recoveries": 0.0,
         "team": 0.0, "excluded_other": 0.0,
         "excluded_miners": sum(m["value"] or 0.0 for m in facts["miners"] if f.sec_ok(m["section"]))}
    # Stope team payroll on gangs outside the scope (e.g. a gang type not found) -- shown as a note only.
    for r in facts["payroll"]:
        if r["kind"] != "recovery" and f.sec_ok(r["section"]) and r["gang_type"] not in SCOPE:
            s["excluded_other"] += r["value"]
    for r in _payroll_rows(f, p):
        if r["kind"] == "recovery":
            s["recoveries"] += r["value"]
            continue
        s["gross" if r["kind"] == "gross" else "corrections"] += r["value"]
        if r["component"] in ("production", "safety"):
            s[r["component"]] += r["value"]
        if r["group"] == "team":
            s["team"] += r["value"]
    s["bonus"] = s["gross"] + s["corrections"]

    wps = [w for w in facts["workplaces"] if f.sec_ok(w["section"])]
    s["m2"] = sum(w["m2"] or 0 for w in wps)
    s["adj_m2"] = sum(w["adj_m2"] or 0 for w in wps)
    s["workplaces"] = sum(1 for w in wps if (w["m2"] or 0) > 0)

    gangs = [g for g in facts["gangs"] if f.sec_ok(g["section"]) and f.type_ok(g["gang_type"])]
    breaking = [g for g in facts["gangs"] if f.sec_ok(g["section"]) and g["gang_type"] == BREAKING]
    s["gangs"] = len(gangs)
    s["breaking_gangs"] = sum(1 for g in breaking if (g["m2"] or 0) > 0)
    s["employees"] = sum(e["n"] for e in facts["employees"] if f.sec_ok(e["section"])
                         and f.type_ok(facts["gang_types"].get(e["gang"], UNMAPPED)))
    return s


def _sum_summaries(items):
    keys = ["production", "safety", "gross", "corrections", "recoveries", "bonus", "team",
            "m2", "adj_m2", "excluded_miners", "excluded_other"]
    tot = {k: sum(i[k] for i in items) for k in keys}
    n = len(items) or 1
    for k in ("gangs", "breaking_gangs", "workplaces", "employees"):
        tot[k] = sum(i[k] for i in items) / n   # monthly average count
    tot["periods"] = len(items)
    tot["partial_periods"] = [i["period"] for i in items if i["partial"]]
    tot["r_per_m2"] = tot["bonus"] / tot["m2"] if tot["m2"] else None
    tot["m2_per_gang"] = (tot["m2"] / n) / tot["breaking_gangs"] if tot["breaking_gangs"] else None
    return tot


# ---------------------------------------------------------------- API functions

def meta():
    ps = periods()
    latest = period_facts(ps[-1])
    sections, types = set(), set()
    for p in ps[-12:]:
        for r in period_facts(p)["payroll"]:
            if r["kind"] != "recovery" and r["gang_type"] in SCOPE:
                sections.add(r["section"])
                types.add(r["gang_type"])
    # Default to the latest fully paid period so deltas aren't dragged down by a partial month.
    end_idx = len(ps) - 1
    while end_idx > 0 and period_facts(ps[end_idx])["partial"]:
        end_idx -= 1
    return {"periods": ps, "sections": sorted(sections), "gang_types": sorted(types),
            "scope_gang_types": sorted(SCOPE),
            "latest_partial": latest["partial"], "latest_paid_ratio": latest["paid_ratio"],
            "default_start": ps[max(0, end_idx - 11)], "default_end": ps[end_idx]}


def kpis(f):
    cur = _sum_summaries([_period_summary(f, p) for p in f.periods])
    prev_f = f.previous()
    prev = _sum_summaries([_period_summary(prev_f, p) for p in prev_f.periods]) if prev_f else None
    return {"start": f.start, "end": f.end, "current": cur, "previous": prev,
            "previous_range": [prev_f.start, prev_f.end] if prev_f else None}


def trend(f):
    out = []
    for p in f.periods:
        s = _period_summary(f, p)
        facts = period_facts(p)
        by_sec = defaultdict(float)
        for w in facts["workplaces"]:
            if f.sec_ok(w["section"]):
                by_sec[w["section"]] += w["m2"] or 0
        s["m2_by_section"] = dict(by_sec)
        out.append(s)
    return out


def bonus_analysis(f):
    by_type = defaultdict(lambda: {"production": 0.0, "safety": 0.0, "employees": 0})
    per_period = []
    for p in f.periods:
        row = {"period": p, "partial": period_facts(p)["partial"], "by_type": defaultdict(float),
               "by_type_split": defaultdict(lambda: {"production": 0.0, "safety": 0.0}),
               "by_section": defaultdict(lambda: {"production": 0.0, "safety": 0.0})}
        for r in _payroll_rows(f, p):
            if r["kind"] == "recovery" or r["component"] not in ("production", "safety"):
                continue
            by_type[r["gang_type"]][r["component"]] += r["value"]
            row["by_type"][r["gang_type"]] += r["value"]
            row["by_type_split"][r["gang_type"]][r["component"]] += r["value"]
            row["by_section"][r["section"]][r["component"]] += r["value"]
        per_period.append(row)

    # Composition of the bonus from the calc-engine snapshots (an estimate; payroll has no split)
    comp = dict.fromkeys(COMP_KEYS, 0.0)
    comp_periods = 0
    comp_by = defaultdict(lambda: dict.fromkeys(COMP_KEYS, 0.0))   # (period, section) -> components
    for p in f.periods:
        facts = period_facts(p)
        if not facts["comp_team"]:
            continue
        comp_periods += 1
        for r in facts["comp_team"]:
            if f.sec_ok(r["section"]) and f.type_ok(facts["gang_types"].get(r["gang"], UNMAPPED)):
                for k in COMP_KEYS:
                    comp[k] += r[k] or 0
                    comp_by[(p, r["section"])][k] += r[k] or 0

    types = sorted(by_type, key=lambda t: -(by_type[t]["production"] + by_type[t]["safety"]))
    return {
        "by_type": [{"gang_type": t, **by_type[t], "total": by_type[t]["production"] + by_type[t]["safety"]}
                    for t in types],
        "per_period": [{"period": r["period"], "partial": r["partial"], "by_type": dict(r["by_type"]),
                        "by_type_split": {k: dict(v) for k, v in r["by_type_split"].items()},
                        "by_section": {k: dict(v) for k, v in r["by_section"].items()}}
                       for r in per_period],
        "composition": comp,
        "composition_periods": comp_periods,
        "composition_by": [{"period": k[0], "section": k[1], **v} for k, v in sorted(comp_by.items())],
    }


def _gang_bonus(f, p):
    """Earned payroll per gang -> {production, safety} (team codes only)."""
    out = defaultdict(lambda: {"production": 0.0, "safety": 0.0})
    for r in _payroll_rows(f, p):
        if r["kind"] == "recovery" or r["group"] != "team":
            continue
        out[r["gang"]][r["component"]] += r["value"]
    return out


def gang_detail(f):
    """One row per gang-link gang per period, with payroll bonus and workplaces."""
    result = []
    for p in f.periods:
        facts = period_facts(p)
        bonus = _gang_bonus(f, p)
        emps = defaultdict(int)
        for e in facts["employees"]:
            emps[e["gang"]] += e["n"]
        wps = defaultdict(list)
        for w in facts["gang_workplaces"]:
            wps[w["gang"]].append(w)
        # Calc-engine split of each gang's bonus, summed over sections.
        calc = defaultdict(lambda: dict.fromkeys(CALC_PARTS, 0.0))
        for c in facts["comp_team"]:
            for k in CALC_PARTS:
                calc[c["gang"]][k] += c[k] or 0.0
        # The m² is the crew's m² (its breaking, cleaning and backfill gangs share it), so m²/man uses the
        # whole crew's labour, counted over all its gangs whatever the filters.
        crew_lab = defaultdict(int)
        for g in facts["gangs"]:
            if g["crew"]:
                crew_lab[(g["section"], g["crew"])] += emps.get(g["gang"], 0)
        for g in facts["gangs"]:
            if not (f.sec_ok(g["section"]) and f.type_ok(g["gang_type"])):
                continue
            b = bonus.get(g["gang"], {"production": 0.0, "safety": 0.0})
            total = b["production"] + b["safety"]
            m2 = g["m2"] or 0
            result.append({
                "period": p, "section": g["section"], "gang": g["gang"], "gang_type": g["gang_type"],
                "crew": g["crew"], "m2": m2, "adj_m2": g["adj_m2"], "face_advance": g["face_advance"],
                "employees": emps.get(g["gang"], 0),
                "crew_labour": crew_lab[(g["section"], g["crew"])] if g["crew"] else emps.get(g["gang"], 0),
                "production": b["production"], "safety": b["safety"], "bonus": total,
                "r_per_m2": total / m2 if m2 else None, "sqm_range": sqm_bucket(m2),
                "calc": dict(calc[g["gang"]]) if g["gang"] in calc else dict.fromkeys(CALC_PARTS, 0.0),
                "workplaces": sorted(wps.get(g["gang"], []), key=lambda w: -(w["m2"] or 0)),
            })
    _flag_outliers(result)
    return result


OUTLIER_Z = 3.0


def _flag_outliers(items):
    """Robust z-score of log(R/m²) within the same period and gang type; |z| > 3 is flagged."""
    groups = defaultdict(list)
    for r in items:
        if r["r_per_m2"] and r["bonus"] > 0:
            groups[(r["period"], r["gang_type"])].append(math.log(r["r_per_m2"]))
    stats = {}
    for k, v in groups.items():
        if len(v) >= 6:
            med = statistics.median(v)
            mad = statistics.median(abs(x - med) for x in v)
            stats[k] = (med, mad)
    for r in items:
        st = stats.get((r["period"], r["gang_type"]))
        r["median_r_per_m2"] = math.exp(st[0]) if st else None
        r["outlier_z"] = None
        r["outlier"] = None
        if st and st[1] > 0 and r["r_per_m2"] and r["bonus"] > 0:
            z = (math.log(r["r_per_m2"]) - st[0]) / (1.4826 * st[1])
            r["outlier_z"] = z
            if z > OUTLIER_Z:
                r["outlier"] = "high"
            elif z < -OUTLIER_Z:
                r["outlier"] = "low"


def crew_performance(f):
    """Crews ranked by m² over the selected months. A crew's m² is the gang m² its gangs share
    (breaking, cleaning and backfill carry the same GANGTOTALSQM), counted once per crew per month."""
    out = []   # one row per crew per month; the page adds them up for the chosen month/section
    for p in f.periods:
        facts = period_facts(p)
        bonus = _gang_bonus(f, p)
        emps = defaultdict(int)
        for e in facts["employees"]:
            emps[e["gang"]] += e["n"]
        month = {}
        for g in facts["gangs"]:
            # Crew Performance: each crew is represented by its breaking gang only.
            if (not g["crew"] or g["gang_type"] != BREAKING
                    or not (f.sec_ok(g["section"]) and f.type_ok(g["gang_type"]))):
                continue
            key = (g["section"], g["crew"])
            m = month.setdefault(key, {"m2": 0.0, "labour": 0, "bonus": 0.0, "gangs": set()})
            m["m2"] = max(m["m2"], g["m2"] or 0)
            m["labour"] += emps.get(g["gang"], 0)
            b = bonus.get(g["gang"], {"production": 0.0, "safety": 0.0})
            m["bonus"] += b["production"] + b["safety"]
            m["gangs"].add(g["gang"])
        for (sec, crew), m in month.items():
            out.append({"period": p, "section": sec, "crew": crew, "m2": m["m2"],
                        "labour": m["labour"], "bonus": m["bonus"], "gangs": len(m["gangs"])})
    return out


_labour_cache = {}
LABOUR_BONUS = CALC_BONUS


def _labour_period(p):
    """PARTICIPANTSEARN<p> as #participants filters it (no officials; people with a stope team, face advance,
    top-up or safety bonus): shifts worked per section and wage code, and the month's measuring shifts per
    section (MONTHSHIFTS of the first crew in the section, as in the Audit Pack SQL)."""
    if p in _labour_cache:
        return _labour_cache[p]
    _period_ok(p)
    cols = {r["c"] for r in rows("""SELECT UPPER(COLUMN_NAME) AS c FROM INFORMATION_SCHEMA.COLUMNS
                                     WHERE TABLE_NAME = :t""", t=f"PARTICIPANTSEARN{p}")}
    out = {"shifts": [], "measuring": []}
    if cols:
        have = [c for c in LABOUR_BONUS if c in cols]
        cond = "(" + " OR ".join(f"TRY_CAST({c} AS float) <> 0" for c in have) + ")"
        where = f"FROM PARTICIPANTSEARN{p} WHERE RTRIM(EMPLOYEETYPE) <> '1 - OFFICIALS' AND {cond}"
        shifts = "SUM(TRY_CAST(SHIFTSWORKED AS float))" if "SHIFTSWORKED" in cols else "CAST(NULL AS float)"
        bonus = " + ".join(f"ISNULL(TRY_CAST({c} AS float), 0)" for c in have)
        out["shifts"] = rows(f"""SELECT RTRIM(SECTION) AS section, UPPER(RTRIM(GANGTYPE)) AS gang_type,
                                        RTRIM(PROCESSCODE) AS processcode, RTRIM(WAGECODE) AS wagecode,
                                        MAX(RTRIM(WAGE_DESCRIPTION)) AS descr, COUNT(*) AS people,
                                        {shifts} AS shifts, SUM({bonus}) AS bonus
                                 {where} GROUP BY SECTION, GANGTYPE, PROCESSCODE, WAGECODE""")
        for r in out["shifts"]:
            r["gang_type"] = _type(r["gang_type"])
        if "MONTHSHIFTS" in cols:
            order = "CREW" if "CREW" in cols else "GANG"
            out["measuring"] = rows(f"""SELECT section, ms FROM (
                    SELECT RTRIM(SECTION) AS section, TRY_CAST(MONTHSHIFTS AS float) AS ms,
                           ROW_NUMBER() OVER (PARTITION BY SECTION ORDER BY {order}) AS rn {where}) x
                    WHERE rn = 1""")
    _labour_cache[p] = out
    return out


def labour_analysis(f):
    """Rows per month and section for the Labour Analysis tab; the page adds them up for the chosen
    period / section / wage code. m² = actual m², bonus = stope team payroll (same as the dashboard)."""
    shifts, measuring, m2, bonus = [], [], [], []
    for p in f.periods:
        lab = _labour_period(p)
        # Same gang-type scope as the m² and bonus.
        shifts += [{"period": p, **r} for r in lab["shifts"] if f.sec_ok(r["section"]) and f.type_ok(r["gang_type"] or "")]
        measuring += [{"period": p, **r} for r in lab["measuring"] if f.sec_ok(r["section"])]
        sec_m2 = defaultdict(float)
        for w in period_facts(p)["workplaces"]:
            if f.sec_ok(w["section"]):
                sec_m2[w["section"]] += w["m2"] or 0
        m2 += [{"period": p, "section": s, "m2": v} for s, v in sec_m2.items()]
        sec_b = defaultdict(float)
        for r in _payroll_rows(f, p):
            if r["kind"] != "recovery" and r["component"] in ("production", "safety"):
                sec_b[r["section"]] += r["value"]
        bonus += [{"period": p, "section": s, "bonus": v} for s, v in sec_b.items()]
    return {"shifts": shifts, "measuring": measuring, "m2": m2, "bonus": bonus}


# ---------------------------------------------------------------- crew labour (Labour Analysis)

# Daily attendance codes in BONUSSHIFTS (ADTeam event status, Moab policy REV04 page 20 — the same Harmony
# code table Doornkop uses), compared case-sensitively. Worked, effective and AWOP shifts come from the
# system's own SHIFTS_WORKED / EFF_SHIFTS / AWOP_SHIFTS columns; the codes split the other days into sick
# leave, rostered / scheduled off days and other lost shifts (leave L l J K, unpaid leave B, study H, ...).
SICK_CODES = ("C", "c", "S", "s", "$", "p", "m", "M", "f", "F", "I", "2", "7")
OFF_CODES = ("-", "#", "=", "E", "P", "O", "R", "r", "")
WORK_CODES = ("U", "u", "W", "w", "Q", "T", "t", "D", "d", "a", "4", "5", "6", "8", "h", "n", "e", "q", "1",
              "~", "v", "^", "g", "y", "0", "£", "¥")
AWOP_CODES = ("A", "Â", "b", "+")
_shift_cache = {}


def _sql_list(codes):
    return ", ".join("'" + c.replace("'", "''") + "'" for c in codes)


def _shifts_load(ps):
    """One pass over BONUSSHIFTS for the months ps: per section / gang / employee shifts worked, effective,
    AWOP (system columns) and the days coded as sick leave or other lost shifts."""
    days = sorted((c for c in _cols("BONUSSHIFTS") if re.fullmatch(r"DAY\d+", c)), key=lambda c: int(c[3:]))
    sick_set, known = set(SICK_CODES), set(SICK_CODES + OFF_CODES + WORK_CODES + AWOP_CODES)
    out = {q: {} for q in ps}
    # The day codes are counted here, not in SQL: a case-sensitive CROSS APPLY over every day column took ~3 s a month.
    agg = {}
    for r in rows(f"""
        SELECT RTRIM(PERIOD) AS p, RTRIM(SECTION) AS section, UPPER(RTRIM(GANG)) AS gang, RTRIM(EMPLOYEE_NO) AS emp,
               TRY_CAST(SHIFTS_WORKED AS float) AS worked, TRY_CAST(AWOP_SHIFTS AS float) AS awop,
               TRY_CAST(EFF_SHIFTS AS float) AS eff, {", ".join(days)}
        FROM BONUSSHIFTS
        WHERE PERIOD IN ({_sql_list(ps)})"""):
        k = (r["p"], r["section"], r["gang"], r["emp"])
        g = agg.get(k)
        if g is None:
            g = agg[k] = {"p": r["p"], "section": r["section"], "gang": r["gang"], "emp": r["emp"],
                          "worked": None, "awop": None, "eff": None, "sick": 0, "other": 0}
        for c in ("worked", "awop", "eff"):          # MAX per group, NULLs ignored
            if r[c] is not None and (g[c] is None or r[c] > g[c]):
                g[c] = r[c]
        for d in days:
            v = r[d]
            if v is None:
                continue
            v = v.rstrip()
            if v in sick_set:
                g["sick"] += 1
            if v not in known:
                g["other"] += 1
    for r in agg.values():
        o = out[r.pop("p")]
        o[(r["section"], r["gang"], r["emp"])] = r
        best = o.get((None, r["gang"], r["emp"]))     # any section: most shifts worked, then the first section
        if best is None or ((r["worked"] or 0), [-ord(ch) for ch in r["section"]]) > ((best["worked"] or 0), [-ord(ch) for ch in best["section"]]):
            o[(None, r["gang"], r["emp"])] = r
        # Last resort for people whose register rows sit under another gang code: their month in that section.
        e = o.setdefault((r["section"], None, r["emp"]), {"worked": 0.0, "awop": 0.0, "eff": 0.0, "sick": 0, "other": 0})
        for k in ("worked", "awop", "eff", "sick", "other"):
            e[k] += r[k] or 0
    return out


def warm_shifts(ps=None):
    """Make sure every month's register summary is in memory: from disk if unchanged, else one SQL pass."""
    ps = ps or periods()
    fps = _fingerprints()
    missing = []
    for q in ps:
        fp = fps.get(q, "none")
        hit = _shift_cache.get(q)
        if hit and hit[0] == fp:
            continue
        data = _disk_load("shifts_" + q, fp)
        if data is None:
            missing.append(q)
        else:
            _shift_cache[q] = (fp, data)
    if missing:
        for i in range(0, len(missing), 12):   # one pass per 12 months keeps each query small
            chunk = missing[i:i + 12]
            for q, data in _shifts_load(chunk).items():
                fp = fps.get(q, "none")
                _disk_save("shifts_" + q, fp, data)
                _shift_cache[q] = (fp, data)


def _shifts_period(p):
    _period_ok(p)
    if p not in _shift_cache:
        warm_shifts([p])
    return _shift_cache[p][1]


def crew_labour(f):
    """Labour per breaking crew (its BREAKNET and CLEANNET gangs — the gangs whose shifts count for the policy's
    efficiency; backfill crews are left out, policy 6.1.2.3) for the Labour Analysis tab.
    crews: one row per crew per month (average labour, m², incidents);
    rows:  one row per crew x month x gang type x wage code (people, shifts, bonus paid, penalties).
    Average labour = the gang's effective shifts (GANGSHIFTS) ÷ the month's measuring shifts (MONTHSHIFTS)."""
    crews, out = [], []
    for p in f.periods:
        facts = period_facts(p)
        shifts = _shifts_period(p)
        gangs = {g["gang"]: g for g in facts["gangs"]}
        members = {}
        for g in facts["gangs"]:
            if g["crew"] and g["gang_type"] == BREAKING and f.sec_ok(g["section"]):
                members.setdefault((g["section"], g["crew"]), [])
        for g in facts["gangs"]:
            key = (g["section"], g["crew"])
            if key in members and g["gang_type"] in (BREAKING, CLEANING) and f.type_ok(g["gang_type"]):
                members[key].append(g)
        for (sec, crew), ms in members.items():
            brk = [g for g in ms if g["gang_type"] == BREAKING]
            if not brk:
                continue
            crews.append({"period": p, "section": sec, "crew": crew,
                          "labour_breaking": sum(g["labour"] or 0 for g in brk),
                          "labour_cleaning": sum(g["labour"] or 0 for g in ms if g["gang_type"] != BREAKING),
                          "m2": max(g["m2"] or 0 for g in brk),
                          "phys": None,
                          "incidents": sum(1 for g in brk if g["safety_ind"] not in ("0", "")),
                          "gc_failures": sum(1 for g in brk if g["gc_ind"] not in (None, "0")),
                          "gangs": sorted(g["gang"] for g in ms)})
        gang_crew = {g["gang"]: key for key, ms in members.items() for g in ms}
        # One record per person per crew. A person can be paid in the crew's breaking AND cleaning gang:
        # shifts worked / effective are split per gang (added up), while paid shifts (SHIFTSWORKED) and
        # the AWOP / sick / other days describe the whole person (counted once). The person is shown under
        # the gang where they worked most.
        rows_of = defaultdict(list)
        for person in facts["people"]:
            if person["gang"] in gang_crew:
                rows_of[(gang_crew[person["gang"]], person["emp"])].append(person)
        # Paid shifts of a person per crew, and over all their crews in a section (for sharing a fallback month).
        emp_paid_shifts = defaultdict(float)
        for ((sec, crew), emp), prs in rows_of.items():
            emp_paid_shifts[(emp, min(r["section"] for r in prs))] += max(r["paid_shifts"] for r in prs)
        persons = {}
        for key, prs in rows_of.items():
            emp = key[1]
            r = {"wagecode": prs[0]["wagecode"] or "", "descr": prs[0]["wage_descr"] or "",
                 "rep": any(x["rep_ind"] not in ("", "0") for x in prs), "worked": 0.0, "eff": 0.0,
                 "paid_shifts": max(x["paid_shifts"] for x in prs), "awop_shifts": 0.0, "sick": 0.0, "other": 0.0,
                 "production": 0.0, "safety": 0.0, "awop_rand": 0.0, "safety_penalty": 0.0}
            # Register row per calc row: same section + gang, else the gang in any section (most shifts worked).
            matched, worked_in = {}, defaultdict(float)
            for x in prs:
                sh = shifts.get((x["section"], x["gang"], emp)) or shifts.get((None, x["gang"], emp))
                if sh:
                    matched[(sh["section"], sh["gang"])] = sh
                    worked_in[x["gang"]] = max(worked_in[x["gang"]], sh["worked"] or 0)
            if matched:
                for sh in matched.values():
                    r["worked"] += sh["worked"] or 0
                    r["eff"] += sh["eff"] or 0
                    r["awop_shifts"] = max(r["awop_shifts"], sh["awop"] or 0)
                    r["sick"] = max(r["sick"], sh["sick"] or 0)
                    r["other"] = max(r["other"], sh["other"] or 0)
            else:
                # No register row under the crew's gangs: the person's month in their section, shared over their
                # crews there in proportion to paid shifts.
                sec = min(x["section"] for x in prs)
                whole = shifts.get((sec, None, emp))
                tot = emp_paid_shifts[(emp, sec)]
                share = r["paid_shifts"] / tot if tot else 0
                if whole:
                    r["worked"], r["eff"] = (whole["worked"] or 0) * share, (whole["eff"] or 0) * share
                    r["awop_shifts"], r["sick"], r["other"] = ((whole[k] or 0) * share for k in ("awop", "sick", "other"))
            gangs_of = sorted({x["gang"] for x in prs})
            r["main"] = max(gangs_of, key=lambda gg: (worked_in.get(gg, 0), [-ord(ch) for ch in gg]))
            for gg in gangs_of:                                   # payroll is per person and gang: add it once
                paid = facts["emp_paid"].get(f"{emp}|{gg}", {"production": 0.0, "safety": 0.0})
                r["production"] += paid["production"]
                r["safety"] += paid["safety"]
            for x in prs:
                r["awop_rand"] += x["awop"] + x["awop_safety"]
                g = gangs[x["gang"]]
                # Safety bonus lost on a dressing / LTI / loss of life / Golden Control failure: the safety bonus is
                # 100% of the breaking bonus (policy 6.2), so the loss is the person's safety below their break bonus.
                if (g["safety_pct"] if g["safety_pct"] is not None else 1) < 1 and x["breaking"] > 0:
                    r["safety_penalty"] += min(0.0, x["safety_base"] - x["breaking"])
            persons[key] = r
        agg = {}
        for ((sec, crew), emp), r in persons.items():
            gt = gangs[r["main"]]["gang_type"]
            a = agg.setdefault((sec, crew, gt, r["wagecode"]), {
                "period": p, "section": sec, "crew": crew, "gang_type": gt, "wagecode": r["wagecode"], "descr": r["descr"],
                "employees": 0, "reps": 0, "worked": 0.0, "eff": 0.0, "paid_shifts": 0.0, "awop_shifts": 0.0, "sick": 0.0,
                "other": 0.0, "production": 0.0, "safety": 0.0, "awop_rand": 0.0, "sick_rand": 0.0, "safety_penalty": 0.0})
            a["employees"] += 1
            a["reps"] += r["rep"]
            for k in ("worked", "eff", "paid_shifts", "awop_shifts", "sick", "other", "production", "safety",
                      "awop_rand", "safety_penalty"):
                a[k] += r[k]
            # Estimate: bonus per paid shift x shifts lost to sick leave (the bonus is pro-rata on shifts).
            if r["paid_shifts"] > 0:
                a["sick_rand"] += (r["production"] + r["safety"]) / r["paid_shifts"] * r["sick"]
        reps = defaultdict(set)
        for (key, emp), r in persons.items():
            if r["rep"]:
                reps[key].add(emp)
        for c in crews:
            if c["period"] == p:
                c["rep_emps"] = sorted(reps.get((c["section"], c["crew"]), ()))
        out.extend(agg.values())
    # The Labour Analysis page uses Mponeng's field names next to these.
    for c in crews:
        c.update(lab_b=c["labour_breaking"], lab_c=c["labour_cleaning"],
                 lab_t=c["labour_breaking"] + c["labour_cleaning"], lti=c["incidents"], reps=c["rep_emps"])
    for r in out:
        r.update(shifts=r["worked"], prod=r["production"], awop_pen=r["awop_rand"], awop_pen_safety=0.0,
                 avail=r["worked"] + r["awop_shifts"] + r["sick"] + r["other"])
    return {"crews": crews, "people": out}


def section_ranking(f):
    out = []
    secs = set()
    for p in f.periods:
        facts = period_facts(p)
        secs |= {w["section"] for w in facts["workplaces"]}
        secs |= {r["section"] for r in facts["payroll"] if r["kind"] != "recovery" and r["gang_type"] in SCOPE}
    for s in sorted(secs):
        if not f.sec_ok(s):
            continue
        sf = Filters(f.start, f.end, [s], f.gang_types)
        tot = _sum_summaries([_period_summary(sf, p) for p in sf.periods])
        out.append({"section": s, "bonus": tot["bonus"], "production": tot["production"],
                    "safety": tot["safety"], "m2": tot["m2"], "adj_m2": tot["adj_m2"],
                    "r_per_m2": tot["r_per_m2"],
                    "breaking_gangs": tot["breaking_gangs"], "m2_per_gang": tot["m2_per_gang"]})
    out.sort(key=lambda r: (r["r_per_m2"] is None, r["r_per_m2"] or 0))
    return out


SQM_BUCKETS = [(0, 0.0001, "Zero"), (0.0001, 100, "Below 100"), (100, 200, "100 to 200"),
               (200, 250, "200 to 250"), (250, 300, "250 to 300"), (300, 350, "300 to 350"),
               (350, 400, "350 to 400"), (400, 500, "400 to 500"), (500, 1e12, "Greater 500")]


def sqm_bucket(m2):
    for lo, hi, label in SQM_BUCKETS:
        if lo <= (m2 or 0) < hi:
            return label
    return SQM_BUCKETS[-1][2]


def sqm_distribution(f):
    labels = [label for _, _, label in SQM_BUCKETS]
    buckets = {label: {"bucket": label, "gangs": 0, "m2": 0.0, "production": 0.0, "safety": 0.0,
                       "employees": 0, "calc": dict.fromkeys(CALC_PARTS, 0.0)} for label in labels}
    per_period = {p: {"period": p, "counts": {label: 0 for label in labels}, "gangs": 0, "m2": 0.0,
                      "production": 0.0, "safety": 0.0} for p in f.periods}
    for r in gang_detail(f):
        if r["gang_type"] != BREAKING:   # Gang m² Range: breaking gangs only
            continue
        label = sqm_bucket(r["m2"])
        for agg in (buckets[label], per_period[r["period"]]):
            agg["gangs"] += 1
            agg["m2"] += r["m2"]
            agg["production"] += r["production"]
            agg["safety"] += r["safety"]
        buckets[label]["employees"] += r["employees"]
        for k in CALC_PARTS:
            buckets[label]["calc"][k] += r["calc"][k]
        per_period[r["period"]]["counts"][label] += 1
    out = list(buckets.values())
    for b in out:
        b["bonus"] = b["production"] + b["safety"]
        b["avg_bonus_per_gang"] = b["bonus"] / b["gangs"] if b["gangs"] else None
    periods_out = list(per_period.values())
    for r in periods_out:
        r["bonus"] = r["production"] + r["safety"]
    return {"buckets": out, "labels": labels, "per_period": periods_out}


# Outcome buckets per bonus part (policy MA_202507_STPTEAM_REV 04). Each breaking crew is classified from its
# breaking gang's settings in the bonus system (GANGLINKEARN<P>: the factor / % the system gave the gang), the
# rand is the crew's own calc amount for that part.
OUTCOMES = {
    "area": [
        ("none", "×1.00 — no area mined factor", "below 240 m² normal crew, 164 m² wide raise, 218 m² pillar / ledging (policy 6.1.5.2)"),
        ("low", "×1.025 – ×1.10", "240–299 m² normal crew (wide raise 164–204, pillar / ledging 218–272): on break, sweepings and safety"),
        ("mid", "×1.125 – ×1.175", "300–449 m² normal crew (wide raise 205–306, pillar / ledging 273–408)"),
        ("high", "×1.20 – ×1.25", "450 m² and more normal crew (wide raise 307+, pillar / ledging 409+)"),
    ],
    "sweepings": [
        ("paid", "Paid — sweepings within standard", "100% of the breaking bonus when sweepings are to standard on measuring day (6.1.6)"),
        ("lost", "Lost — sweepings not to standard", "no sweepings bonus, not carried over (the system pays up to 9 m)"),
    ],
    "face_advance": [
        ("paid", "Face advance bonus paid", "crew face advance on the FA table: from 7 m (R220) to 40 m (R10 450); wide raise from 12.5 m (6.1.3)"),
        ("none", "No face advance bonus", "crew face advance below the table's first step"),
    ],
    "topup": [
        ("paid", "Top-up paid", "face length ≥17 m: 300 m² R770 … 600 m² R1 980; <17 m: 200 m² R770, 281 m² R1 210 (6.1.4)"),
        ("lost_sweep", "Lost — sweepings not to standard", "crew forfeits the top-up when sweepings are not to standard (6.1.4c)"),
        ("lost_safety", "Lost — safety indicator on the crew", "the system forfeits the top-up for any crew safety indicator; the policy says an LTI (6.1.4b)"),
        ("none", "Not earned — m² below the top-up band", "below 300 m² (face length ≥17 m) or 200 m² (<17 m)"),
    ],
    "safety": [
        ("full", "Full — 100% of the breaking bonus", "no dressings, no stop note (6.2.1)"),
        ("partial", "Partial — 75%", "1 dressing case, no LTI (6.2.2)"),
        ("reduced", "Reduced — 50%", "an LTI or 2+ dressings, or 1 Golden Control failure (6.2.3, 6.2.8)"),
        ("lost", "Lost — 0%", "loss of life in the section, more than 1 Golden Control failure, or LTI + Golden Control failure (6.2.4, 6.2.8)"),
        ("other", "Other", "not matching a policy step"),
    ],
    "gcontrol": [
        ("none", "No Golden Control failure", "6.2.7"),
        ("one", "1 Golden Control failure (G)", "−50% of the safety bonus"),
        ("two", "More than 1 Golden Control failure (GG)", "−100% of the safety bonus"),
        ("na", "Not recorded", "Golden Control indicators started with REV04 (July 2025)"),
    ],
    "awop": [
        ("none", "No AWOP in the crew", ""),
        ("one", "Crew members with 1 AWOP (none with 2+)", "1 AWOP = −50% of that person's bonus (policy 7: 50% per AWOP shift)"),
        ("two", "Crew members with 2+ AWOPs", "2 or more AWOPs = −100% of that person's bonus"),
    ],
    "penalty": [
        ("none", "No penalty", "Production bonus penalty form (Annexure 4)"),
        ("penalised", "Penalty form applied to the crew", "part or all of the bonus withheld (policy 9)"),
    ],
}
EXTRA_FLAGS = [
    ("wr", "Crews on wide raise panels", "wide raise rate ×3 on m² and the wide raise FA and area tables"),
    ("pillar", "Crews on pillar / difficult mining panels", "difficult mining 'on m²' factor: pillar ×1.5, winze ×1.3 / ×1.5, shaft pillar, re-establishment, below level (6.1.5.1)"),
    ("ledge", "Crews on ledging", "ledging rate ×1.25 and the pillar / ledging area table"),
    ("oncond", "Crews with a channel width / steep / ledging factor on the bonus", "×1.25 – ×2 on break, sweepings and safety (6.1.5.4 – 6.1.5.7)"),
    ("rep", "Crews with a safety representative", "+50% of the representative's own safety bonus (6.2.9)"),
]
OUTCOME_AMOUNT = {"area": "breaking", "sweepings": "sweepings", "face_advance": "face_advance", "topup": "topup",
                  "safety": "safety", "gcontrol": "safety", "awop": "awop", "penalty": "penalty"}


def _crew_record(members):
    """Add up a breaking gang's people into one crew record."""
    keys = ("breaking", "sweepings", "face_advance", "topup", "safety", "awop", "penalty")
    crew = {k: sum(m[k] or 0 for m in members) for k in keys}
    crew["awop_pct"] = min((m["awop_pct"] or 0) for m in members)        # worst member
    crew["rep"] = any(m["rep_ind"] not in ("", "0") for m in members)
    return crew


def _classify(crew, g):
    out = {}
    adj = g.get("area_factor") or 1
    out["area"] = "none" if adj <= 1.0001 else "low" if adj < 1.1199 else "mid" if adj < 1.1999 else "high"
    swept = (g.get("sweep_factor") or 0) > 0
    out["sweepings"] = "paid" if swept else "lost"
    out["face_advance"] = "paid" if crew["face_advance"] > 0.005 else "none"
    if crew["topup"] > 0.005:
        out["topup"] = "paid"
    elif not swept:
        out["topup"] = "lost_sweep"
    elif (g.get("crew_safety_ind") or "0") not in ("0", ""):
        out["topup"] = "lost_safety"
    else:
        out["topup"] = "none"
    pct = g.get("safety_pct")
    out["safety"] = ("full" if pct is not None and pct >= 0.999 else "partial" if pct is not None and abs(pct - 0.75) < 0.01
                     else "reduced" if pct is not None and abs(pct - 0.5) < 0.01 else "lost" if pct is not None and pct <= 0.001
                     else "other")
    gc = g.get("gc_ind")
    out["gcontrol"] = "na" if gc is None else "two" if gc == "GG" else "one" if gc == "G" else "none"
    out["awop"] = "two" if crew["awop_pct"] <= -100 else "one" if crew["awop_pct"] <= -50 else "none"
    out["penalty"] = "penalised" if crew["penalty"] < -0.005 else "none"
    flags = []
    rt = (g.get("rate_type") or "").upper()
    if rt == "WIDE RAISE":
        flags.append("wr")
    if rt == "PILLAR":
        flags.append("pillar")
    if rt == "LEDGING":
        flags.append("ledge")
    if (g.get("cond_rate") or 1) > 1.0001:
        flags.append("oncond")
    if crew["rep"]:
        flags.append("rep")
    return out, flags


def bonus_outcomes(f):
    """Breaking crews (one breaking gang per month) per bonus outcome, with the rand involved."""
    counts = {comp: {key: {"people": 0, "rand": 0.0} for key, _, _ in buckets}
              for comp, buckets in OUTCOMES.items()}
    flags = {key: {"people": 0, "rand": 0.0} for key, _, _ in EXTRA_FLAGS}
    total_people = 0
    periods_used = 0
    for p in f.periods:
        facts = period_facts(p)
        if not facts["people"]:
            continue
        periods_used += 1
        gang_info = {g["gang"]: g for g in facts["gangs"]}
        gangs = defaultdict(list)
        for person in facts["people"]:
            gt = facts["gang_types"].get(person["gang"], UNMAPPED)
            if gt == BREAKING and f.sec_ok(person["section"]) and f.type_ok(gt):
                gangs[person["gang"]].append(person)
        for gang, members in gangs.items():
            crew = _crew_record(members)
            if not crew["breaking"]:
                continue
            total_people += 1
            out, fl = _classify(crew, gang_info.get(gang, {}))
            for comp, key in out.items():
                counts[comp][key]["people"] += 1
                counts[comp][key]["rand"] += crew[OUTCOME_AMOUNT[comp]]
            for key in fl:
                flags[key]["people"] += 1
                flags[key]["rand"] += crew["breaking"]
    return {
        "total_people": total_people,
        "periods": periods_used,
        "components": [{"component": comp,
                        "rows": [{"key": key, "label": label, "rule": rule, **counts[comp][key]}
                                 for key, label, rule in buckets]}
                       for comp, buckets in OUTCOMES.items()],
        "flags": [{"key": key, "label": label, "rule": rule, **flags[key]}
                  for key, label, rule in EXTRA_FLAGS],
    }


# ---------------------------------------------------------------- policy vs system (read only)

# Policy MA_202507_STPTEAM_REV 04 values, used to flag where the bonus system's settings differ.
POLICY_REV04 = {
    "designation": {"Team Leader": (1.6, ["007E084", "007M001", "007M086", "008M002"]),
                    "Crew Supervisor": (1.4, ["004E016", "004E060", "005E002", "005M002", "005M074", "005M076", "005M082"]),
                    "Rock Drill Operator": (1.2, ["05UM001", "05UM002"]),
                    "Winch Operator": (1.2, ["04UM075"]),
                    "Blasting Assistant": (1.1, ["004M073"])},
    "break_points": [(9.5, 257.25), (20, 917.00), (30, 1368.14), (45, 2405.65), (80, 2960.67)],
    "fa_points": {"STOPING": [(7, 220), (40, 10450)], "LEDGING": [(7, 220), (40, 10450)],
                  "WIDE RAISE": [(12.5, 220), (51.9, 10450)]},
    "topup_ge17": [(300, 770), (400, 1210), (500, 1430), (600, 1980)],
    "topup_lt17": [(200, 770), (281, 1210)],
    "area": {"STOPING": [220, 240, 260, 280, 300, 350, 400, 450, 500],
             "WIDE RAISE": [150, 164, 177, 191, 205, 239, 273, 307, 341],
             "PILLAR": [200, 218, 236, 255, 273, 318, 364, 409, 455],
             "LEDGING": [200, 218, 236, 255, 273, 318, 364, 409, 455]},
    "area_factors": [1, 1.025, 1.05, 1.1, 1.125, 1.15, 1.175, 1.2, 1.25],
    "safety": {"0": 1, "D1": 0.75, "L1": 0.5, "D2": 0.5, "D1L1": 0.5, "L2": 0, "D2L1": 0, "LOL": 0},
    "gcontrol": {"0": 1, "G": 0.5, "GG": 0},
    "sweep_middle_m": 4.6, "sweep_top_m": 5.0, "sweep_moving_m": 9.0,
    "awop1": -50, "awop2": -100, "safety_rep": 0.5,
    "indirect": 0.6, "indirect_services": 0.7,
    "channel": [(110, 169, 1.25), (170, 9999, 2)], "steep": [(35, 60, 1.25), (60, 99, 1.35)], "ledge": 1.25,
    "difficulty": {"PILLAR": 1.5, "WINZEBREASTMINING": 1.3, "WINZESOUTHSIDE": 1.5, "SHAFTPILLAR_NS": 1.3,
                   "SHAFTPILLAR _WITHOUT_NS": 2, "RE-ESTABLISHMENT": 3, "BELOW_LEVEL": 3},
    "below_level_m2": (220, 250),
}


def _num_or_none(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def system_parameters(p):
    """The bonus system's own settings for period p (RATES table), grouped by rate type."""
    def load():
        rates = defaultdict(list)
        for r in rows("""
            SELECT RTRIM(RATE_TYPE) AS t, RTRIM(LOW_VALUE) AS lo, RTRIM(HIGH_VALUE) AS hi, RTRIM(RATE) AS rate
            FROM RATES WHERE RTRIM(PERIOD) = :p""", p=p):
            rates[r["t"]].append(r)
        return {"period": p, "rates": dict(rates)}
    return _cached(("sysparams", p), load, ttl=LATEST_TTL)


def _lookup(rates, t, x):
    """Rate of rate type t for the numeric value x (LOW_VALUE <= x <= HIGH_VALUE), as iCalc looks it up."""
    for r in rates.get(t, []):
        lo, hi = _num_or_none(r["lo"]), _num_or_none(r["hi"])
        if lo is not None and hi is not None and lo <= x <= hi:
            return _num_or_none(r["rate"]) if _num_or_none(r["rate"]) is not None else r["rate"]
    return None


def _by_low(rates, t):
    return {r["lo"]: r["rate"] for r in rates.get(t, [])}


def _settings(params):
    """Each policy setting next to the bonus system's own value. Nothing is recalculated: the system values are
    looked up in its RATES table exactly as it stores them."""
    R, P = params["rates"], POLICY_REV04
    out = []

    def add(group, label, system, policy, ok, note=""):
        out.append({"group": group, "label": label, "system": system, "policy": policy, "differs": not ok, "note": note})

    def f2(v):
        return "—" if v is None else (f"{v:,.2f}" if isinstance(v, float) else str(v))

    # Rate tables
    for x, want in P["break_points"]:
        got = _lookup(R, "STOPE TEAM BREAKING BONUS", x)
        add("rates", f"Breaking bonus at {x:g} m²/man", f"R {f2(got)}", f"R {want:,.2f}",
            got is not None and abs(got - want) < 0.01, "Annexure 1")
    for rt, pts in P["fa_points"].items():
        for x, want in pts:
            got = _lookup(R, f"{rt} FACE ADVANCE BONUS", x)
            add("rates", f"Face advance bonus — {rt.lower()} at {x:g} m", f"R {f2(got)}", f"R {want:,.2f}",
                got is not None and abs(got - want) < 0.01, "6.1.3 table")
    types = {r["rate"]: r for r in R.get("PERFORMANCE RATETYPE", [])}
    ge17 = next((t for t in types if "GREATER" in t.upper()), None)
    lt17 = next((t for t in types if "LESS" in t.upper()), None)
    for name, tname, pts in (("face length ≥17 m", ge17, P["topup_ge17"]), ("face length <17 m", lt17, P["topup_lt17"])):
        for m2, want in pts:
            got = _lookup(R, tname, m2) if tname else None
            add("rates", f"Top-up at {m2} m² ({name})", f"R {f2(got)}", f"R {want:,}",
                got is not None and abs(got - want) < 0.01, "6.1.4")
    if ge17 and lt17:
        b1, b2 = types[lt17], types[ge17]
        add("rates", "Top-up face-length bands", f"{b1['lo']}–{b1['hi']} m / {b2['lo']}–{b2['hi']} m",
            "≤16.999 m / ≥17 m", _num_or_none(b2["lo"]) == 17 and (_num_or_none(b1["hi"]) or 0) >= 16.999,
            "a face length between the two bands gets no top-up rate type")
    for rt, starts in P["area"].items():
        tname = f"{rt} ADJUSTMENT RATE"
        got = [_lookup(R, tname, m2) for m2 in starts]
        add("rates", f"Area mined factor — {rt.lower()} ({starts[1]} … {starts[-1]} m²)",
            " / ".join(f2(v) for v in got), " / ".join(f"{v:g}" for v in P["area_factors"]),
            all(v is not None and abs(v - w) < 1e-6 for v, w in zip(got, P["area_factors"])), "6.1.5.2")
    # Safety
    sr = _by_low(R, "SAFETY RATE")
    for ind, want in P["safety"].items():
        got = _num_or_none(sr.get(ind))
        add("safety", f"Safety % for indicator {ind}", f2(got if got is None else got * 100) + ("%" if got is not None else ""),
            f"{want * 100:g}%", got is not None and abs(got - want) < 1e-6, "6.2, 6.2.8")
    gr = _by_low(R, "GCONTROL RATE")
    for ind, want in (("G", 0.5), ("GG", 0)):
        prnt = _num_or_none(_by_low(R, "GCONTROL PENALTY PRINT").get(ind))
        add("safety", f"Golden Control {ind}", "—" if prnt is None else f"{prnt:g}% of safety",
            f"{(want - 1) * 100:g}% of safety", prnt is not None and abs(prnt - (want - 1) * 100) < 1e-6, "6.2.7, 6.2.8")
    rep = _num_or_none(_by_low(R, "SAFETYREP RATE").get("1"))
    add("safety", "Safety representative bonus", "—" if rep is None else f"{rep * 100:g}% of own safety bonus", "50%",
        rep is not None and abs(rep - 0.5) < 1e-6, "6.2.9")
    # Sweepings
    paid_upto = max((_num_or_none(r["hi"]) or 0 for r in R.get("SWEEPINGS RATE", []) if (_num_or_none(r["rate"]) or 0) > 0), default=None)
    add("sweepings", "Sweepings paid up to (distance from the face)", "—" if paid_upto is None else f"{paid_upto:g} m",
        "4.6 m Middle Mine / 5.0 m Top Mine (9 m only when a crew moves panels)", paid_upto is not None and paid_upto <= 5.0,
        "6.1.6.1")
    # AWOP
    aw = _by_low(R, "AWOP PENALTY PERCENTAGE")
    add("penalties", "1 AWOP", f"{f2(_num_or_none(aw.get('1')))}%", "−50%", _num_or_none(aw.get("1")) == -50, "7.1")
    add("penalties", "2+ AWOPs", f"{f2(_num_or_none(aw.get('2')))}%", "−100%", _num_or_none(aw.get("2")) == -100, "7.1 (50% per AWOP shift)")
    # Designation
    tl = {r["lo"]: _num_or_none(r["rate"]) for r in R.get("TEAMLEADER FACTOR", [])}
    for name, (want, codes) in P["designation"].items():
        sys_codes = sorted(c for c, v in tl.items() if v is not None and abs(v - want) < 1e-6 and
                           (name not in ("Rock Drill Operator", "Winch Operator") or c.startswith(("05U", "04U"))))
        if name in ("Rock Drill Operator", "Winch Operator"):
            sys_codes = [c for c in sys_codes if c.startswith("05U" if name == "Rock Drill Operator" else "04U")]
        missing = [c for c in codes if c not in sys_codes]
        extra = [c for c in sys_codes if c not in codes]
        add("factors", f"{name} ×{want:g}", ", ".join(sys_codes) or "—", ", ".join(codes), not missing and not extra,
            ("not in the system: " + ", ".join(missing) if missing else "") +
            ("; " if missing and extra else "") + ("in the system, not in the policy: " + ", ".join(extra) if extra else ""))
    gp = {r["lo"]: _num_or_none(r["rate"]) for r in R.get("GANGTYPE PERC", [])}
    indirect = sorted({f"{k} {v:g}" for k, v in gp.items() if v is not None and v < 1})
    add("factors", "In-direct participants' share of the section average", ", ".join(indirect) or "—",
        "60% in-direct (6.1.6.5), 70% in-direct services (6.1.6.6)",
        any(v is not None and abs(v - 0.6) < 1e-6 for v in gp.values())
        and any(v is not None and abs(v - 0.7) < 1e-6 for v in gp.values()), "6.1.6.5 – 6.1.6.6")
    # Difficult mining
    cw = R.get("CHANNELWIDTH RATE", [])
    add("mining", "Channel width factors", " / ".join(f"{r['lo']}–{r['hi']} cm ×{r['rate']}" for r in cw),
        "110–169 cm ×1.25 / ≥170 cm ×2",
        any(r["lo"] == "110" and _num_or_none(r["hi"]) is not None and _num_or_none(r["hi"]) >= 169 and r["rate"] == "1.25" for r in cw), "6.1.5.1")
    st = R.get("STEEP STOPE RATE", [])
    add("mining", "Steep stope factors", " / ".join(f"{r['lo']}–{r['hi']}° ×{r['rate']}" for r in st if r["rate"] != "1"),
        "35–60° ×1.25 / ≥60° ×1.35 (the text in 6.1.5.8 says +15% / +45%)",
        any(_num_or_none(r["rate"]) == 1.25 for r in st) and any(_num_or_none(r["rate"]) == 1.35 for r in st), "6.1.5.1 vs 6.1.5.8")
    lr = max((_num_or_none(r["rate"]) or 0 for r in R.get("LEDGE RATE", [])), default=None)
    add("mining", "Ledging factor", f"×{f2(lr)}", "×1.25", lr == 1.25, "6.1.5.6")
    dt = {r["lo"]: _num_or_none(r["rate"]) for r in R.get("DIFFICULTY TYPE RATE", [])}
    for k, want in P["difficulty"].items():
        add("mining", f"Difficulty on m² — {k.replace('_', ' ').lower()}", f"×{f2(dt.get(k))}", f"×{want:g}",
            dt.get(k) is not None and abs(dt[k] - want) < 1e-6, "6.1.5.1")
    wr = _num_or_none(_by_low(R, "WIDE RAISE RATE").get("Y"))
    add("mining", "Wide raise factor on m²", f"×{f2(wr)}", "×3 (Annexure 5 example only; not in the 6.1.5.1 table)",
        wr == 3, "documentation gap: the policy table does not list wide raise")
    bl = [r for r in R.get("BELOW_LEVEL FL", [])]
    add("mining", "Below level: crew m² needed", " / ".join(f"{r['lo']}–{r['hi']} m → {r['rate']}" for r in bl),
        "10–19.99 m → 220 m², ≥20 m → 250 m²", {r["rate"] for r in bl} == {"SQM220", "SQM250"}, "6.1.5.12")
    return out


# Rate types the editable simulator can change (everything else in RATES is left as the system has it).
SIM_FIXED_TYPES = ("STOPE TEAM BREAKING BONUS", "SAFETY PENALTY PRINT", "GCONTROL PENALTY PRINT", "SAFETYREP RATE",
                   "SWEEPINGS RATE", "AWOP PENALTY PERCENTAGE", "GANGTYPE PERC", "TEAMLEADER FACTOR", "PERFORMANCE RATETYPE",
                   "CHANNELWIDTH RATE", "STEEP STOPE RATE", "LEDGE RATE", "DIFFICULTY TYPE RATE", "WIDE RAISE RATE")


def _sim_rates(p):
    """RATES of period p for the types the simulator edits: {type: [[low, high, rate], ...]} (strings as stored)."""
    R = system_parameters(p)["rates"]
    topup_types = {r["rate"] for r in R.get("PERFORMANCE RATETYPE", [])}
    out = {}
    for t, rs in R.items():
        if t in SIM_FIXED_TYPES or t in topup_types or t.endswith(" FACE ADVANCE BONUS") or t.endswith(" ADJUSTMENT RATE"):
            out[t] = [[r["lo"], r["hi"], r["rate"]] for r in rs]
    return out


def _wp_row(w, pw):
    one = lambda v: 1.0 if v is None else v
    return [w["eff"] or 0.0, w["adj_m2"] or 0.0, one(w["cond"]), one(pw.get("adj_rate")),
            pw.get("cw") or 0.0, pw.get("dip") or 0.0, pw.get("led") or 0.0,
            one(pw.get("ch_rate")), one(pw.get("st_rate")), one(pw.get("le_rate")),
            (pw.get("difficulty") or "").strip(), one(pw.get("diff_rate")),
            pw.get("wr_raw") or "", one(pw.get("wr_rate"))]


def _sim_model(f, periods_):
    """Everything the browser needs to recalculate the bonus under edited settings.

    The recalculation never rebuilds a bonus from scratch: it scales each person's real calculation parts (breaking,
    sweepings, face advance, top-up, safety, safety rep) by how the edited settings change the rate that part was
    paid at (looked up in the system's own RATES table for that month, band by band), then adds the difference to
    what payroll paid. With nothing edited every ratio is 1, so Current equals payroll to the cent."""
    sets, set_of, set_idx = [], {}, {}
    for p in periods_:
        rates = _sim_rates(p)
        key = json.dumps(rates, sort_keys=True)
        if key not in set_idx:
            set_idx[key] = len(sets)
            sets.append(rates)
        set_of[p] = set_idx[key]

    gangs, gang_ix = [], {}
    cols = ["pi", "section", "gang_type", "gi", "paid_prod", "paid_safety", "has_calc", "brk", "sw", "fa", "tu", "pen",
            "sb", "srep", "tl", "des", "awsh", "gtr", "wc", "rep"]
    people = {c: [] for c in cols}
    for pi, p in enumerate(periods_):
        facts = period_facts(p)
        prod_wp = {(w["section"], w["workplace"]): w for w in facts["workplaces"]}
        wps = defaultdict(dict)                       # gang -> workplace -> row
        for w in facts["gang_workplaces"]:
            wps[w["gang"]].setdefault(w["workplace"], w)
        crew_gangs = defaultdict(list)
        for g in facts["gangs"]:
            if g["crew"]:
                crew_gangs[(g["section"], g["crew"].upper())].append(g["gang"])
        for g in facts["gangs"]:
            if not f.sec_ok(g["section"]):
                continue
            crew = {}
            for name in (crew_gangs.get((g["section"], (g["crew"] or "").upper())) or [g["gang"]]):
                for wk, w in wps.get(name, {}).items():
                    crew.setdefault(wk, w)
            gang_ix[(p, g["gang"])] = len(gangs)
            gangs.append({
                "pi": pi, "s": g["section"], "g": g["gang"], "t": g["gang_type"], "rs": set_of[p],
                "m2c": g["crew_m2"] or 0.0, "fa": g["face_advance"] or 0.0, "rt": g["rate_type"] or "",
                "tt": g["topup_type"] or "", "tr": g["topup_rate"] or 0.0, "si": g["safety_ind"],
                "gc": g["gc_ind"] or "", "sp": g["safety_pct"], "sd": g["sweep_dist"] or 0.0,
                "sf": g["sweep_factor"] or 0.0, "af": g["area_factor"] or 0.0,
                "cb": g["gang_break"] or 0.0, "cs": g["gang_sweepings"] or 0.0, "cf": g["gang_safety"] or 0.0,
                "ca": g["gang_fa"] or 0.0, "cu": g["gang_topup"] or 0.0,
                # crew workplaces for the breaking rate: [m²/man, adjusted m², mining condition factor, adjustment factor,
                # channel width, dip, ledge m², channel / steep / ledge factor, difficulty type, difficulty factor,
                # wide raise flag, wide raise factor] (the raw survey values the difficult-mining factors are looked up from)
                "bw": [_wp_row(w, prod_wp.get((g["section"], wk), {})) for wk, w in crew.items()],
                # this gang's workplaces for the face advance rate: [rate type, m²]
                "fw": [[w["rate_type"] or "", w["m2"] or 0.0] for w in wps.get(g["gang"], {}).values()],
            })
    return sets, set_of, gangs, gang_ix, cols, people



def _sim_row(m, pi, gi, section, gang_type, paid_prod, paid_safety, cp):
    """One person record of the simulator model: what payroll paid and the person's calculation parts."""
    m["pi"].append(pi)
    m["section"].append(section)
    m["gang_type"].append(gang_type)
    m["gi"].append(-1 if gi is None else gi)
    m["paid_prod"].append(round(paid_prod, 4))
    m["paid_safety"].append(round(paid_safety, 4))
    m["has_calc"].append(1 if cp else 0)
    for col, fld in (("brk", "breaking"), ("sw", "sweepings"), ("fa", "face_advance"), ("tu", "topup"),
                     ("pen", "penalty"), ("sb", "safety_base"), ("srep", "safety_rep")):
        m[col].append(round(cp[fld], 4) if cp else 0)
    m["tl"].append(cp["tl_rate"] if cp and cp["tl_rate"] else 1.0)
    m["des"].append(cp["designation_rate"] if cp and cp["designation_rate"] is not None else 1.0)
    m["awsh"].append(cp["awop_shifts"] if cp else 0)
    m["gtr"].append((cp["gang_type_raw"] or "") if cp else "")
    m["wc"].append((cp["wagecode"] or "") if cp else "")
    m["rep"].append((cp["rep_ind"] or "0") if cp else "0")


def simulator_data(f):
    """Policy vs System tab (read only). The bonus system's settings next to the REV04 policy, the paid bonus of
    the selected, fully paid months, and data checks where the system's rules differ from the document.
    Nothing is recalculated: every rand comes from PAYROLL or from the calculation records."""
    periods_ = [p for p in f.periods if not period_facts(p)["partial"]]
    params = system_parameters(periods_[-1]) if periods_ else None
    sim_sets, sim_set_of, sim_gangs, sim_gang_ix, sim_cols, sim_people = _sim_model(f, periods_)
    by_section = defaultdict(lambda: {"production": 0.0, "safety": 0.0, "m2": 0.0})
    by_type = defaultdict(lambda: {"production": 0.0, "safety": 0.0, "people": 0})
    disc = {"sweep_crews": 0, "sweep_rand": 0.0, "breaking_crews": 0, "topup_awop1_people": 0, "topup_awop1_rand": 0.0,
            "topup_lost_dressing": 0, "fl_gap_crews": 0, "both_factor_crews": 0, "lol_sections": [],
            "calc_without_paid": 0.0, "paid_without_calc": 0.0}
    for pi, p in enumerate(periods_):
        facts = period_facts(p)
        for w in facts["workplaces"]:
            if f.sec_ok(w["section"]):
                by_section[w["section"]]["m2"] += w["m2"] or 0
        # One calculation record per person + gang (a person can have several rows in the calc table: sum the parts).
        calc = {}
        for person in facts["people"]:
            ckey = f"{person['emp']}|{person['gang']}"
            c = calc.get(ckey)
            if c is None:
                calc[ckey] = dict(person)
                continue
            for k in ("breaking", "sweepings", "face_advance", "topup", "penalty", "safety_base", "safety_rep"):
                c[k] += person[k]
        for key, paid in facts["emp_paid"].items():
            emp, gang = key.split("|", 1)
            gt = facts["gang_types"].get(gang, UNMAPPED)
            if not (f.sec_ok(paid["section"]) and f.type_ok(gt)):
                continue
            _sim_row(sim_people, pi, sim_gang_ix.get((p, gang)), paid["section"], gt, paid["production"], paid["safety"], calc.get(key))
            s = by_section[paid["section"]]
            s["production"] += paid["production"]
            s["safety"] += paid["safety"]
            t = by_type[gt]
            t["production"] += paid["production"]
            t["safety"] += paid["safety"]
            t["people"] += 1
        gang_info = {g["gang"]: g for g in facts["gangs"]}
        crew_gangs = defaultdict(list)
        for g in facts["gangs"]:
            if g["crew"]:
                crew_gangs[(g["section"], g["crew"])].append(g["gang"])
        lol_secs = {g["section"] for g in facts["gangs"] if g["safety_ind"] == "LOL"}
        for sec in sorted(lol_secs):
            if f.sec_ok(sec):
                still = sum(1 for g in facts["gangs"] if g["section"] == sec and g["gang_type"] == BREAKING
                            and (g["safety_pct"] or 0) > 0)
                disc["lol_sections"].append({"period": p, "section": sec, "crews_still_paid": still})
        for g in facts["gangs"]:
            if g["gang_type"] != BREAKING or not f.sec_ok(g["section"]) or not (g["gang_break"] or 0) > 0:
                continue
            disc["breaking_crews"] += 1
            if (g["sweep_factor"] or 0) > 0 and (g["sweep_dist"] or 0) > POLICY_REV04["sweep_middle_m"]:
                disc["sweep_crews"] += 1
                members = set(crew_gangs.get((g["section"], g["crew"]), [g["gang"]]))
                disc["sweep_rand"] += sum(x["sweepings"] for x in facts["people"] if x["gang"] in members)
            ind = g["crew_safety_ind"] or "0"
            if ind not in ("0", "") and "L" not in ind and (g["sweep_factor"] or 0) > 0:
                disc["topup_lost_dressing"] += 1
            fl = g["face_length"]
            if fl is not None and 16 < fl < 17:
                disc["fl_gap_crews"] += 1
            if (g["wp_adj_rate"] or 1) > 1.0001 and max(g["channel_rate"] or 1, g["steep_rate"] or 1, g["ledge_rate"] or 1) > 1.0001:
                disc["both_factor_crews"] += 1
        # Payroll books a person's whole bonus under one gang while the calculation can split it over several gangs:
        # the calculation rows without a payroll row of the same gang still change when the settings change, so they
        # join the model with nothing paid (the totals stay equal to payroll, the change is counted).
        for ckey, cp in calc.items():
            if ckey in facts["emp_paid"]:
                continue
            gt = facts["gang_types"].get(cp["gang"], UNMAPPED)
            if f.sec_ok(cp["section"]) and f.type_ok(gt):
                _sim_row(sim_people, pi, sim_gang_ix.get((p, cp["gang"])), cp["section"], gt, 0.0, 0.0, cp)
        # Calc vs payroll per employee (payroll books a person's whole bonus under one gang, while the calculation
        # splits it over the person's gangs, so the comparison is per employee, not per employee and gang).
        calc_emp, paid_emp = defaultdict(float), defaultdict(float)
        for x in facts["people"]:
            if f.sec_ok(x["section"]):
                calc_emp[x["emp"]] += x["production"] + x["safety"]
            gt = facts["gang_types"].get(x["gang"], UNMAPPED)
            if f.sec_ok(x["section"]) and f.type_ok(gt) and -60 < (x["awop_pct"] or 0) <= -50 and x["topup_final"] > 0:
                disc["topup_awop1_people"] += 1
                disc["topup_awop1_rand"] += x["topup_final"]
        for key, paid in facts["emp_paid"].items():
            if f.sec_ok(paid["section"]):
                paid_emp[key.split("|", 1)[0]] += paid["production"] + paid["safety"]
        for e in set(calc_emp) | set(paid_emp):
            d = calc_emp[e] - paid_emp[e]
            if d > 0.02:
                disc["calc_without_paid"] += d
            elif d < -0.02:
                disc["paid_without_calc"] -= d
    return {
        "periods": periods_,
        "excluded_partial": [p for p in f.periods if p not in periods_],
        "settings": _settings(params) if params else [],
        "settings_period": params["period"] if params else None,
        "by_section": [{"section": s, **v} for s, v in sorted(by_section.items())],
        "by_type": [{"gang_type": t, **v} for t, v in sorted(by_type.items(), key=lambda kv: -(kv[1]["production"] + kv[1]["safety"]))],
        "policy": {k: v for k, v in POLICY_REV04.items() if k in ("sweep_middle_m", "sweep_top_m", "sweep_moving_m",
                                                                    "indirect", "indirect_services")},
        "discrepancies": disc,
        "model": {"periods": periods_, "rate_sets": sim_sets, "set_of": [sim_set_of[p] for p in periods_],
                  "gangs": sim_gangs, "columns": sim_cols, "data": sim_people, "policy": POLICY_REV04,
                  "m2": [{"section": s, "m2": v["m2"]} for s, v in sorted(by_section.items())]},
    }


# ---------------------------------------------------------------- safety tab

DIRECT_TYPES = ("BREAKNET", "CLEANNET", "BACKFILL")


def _incident_counts(ind, gc):
    """Dressings, LTIs, loss of life and Golden Control failures behind a safety indicator (0, D1, L1, D2, D1L1, L2,
    D2L1, LOL) and a Golden Control indicator (G, GG)."""
    ind = (ind or "0").strip().upper()
    dressings = ltis = lol = 0
    if ind == "LOL":
        lol = 1
    else:
        for kind, n in re.findall(r"([DL])(\d+)", ind):
            if kind == "D":
                dressings += int(n)
            else:
                ltis += int(n)
    gcn = 2 if gc == "GG" else 1 if gc == "G" else 0
    return dressings, ltis, lol, gcn


def safety_analysis(f):
    """Safety bonus paid, safety bonus lost to incidents, and the crews' incidents.

    Paid = payroll code 71 (includes the safety representative bonus). Lost = the safety bonus a person did not get
    because of the crew's safety indicator: the safety bonus is 100% of the breaking bonus (policy 6.2), so the loss is
    the person's safety bonus below their breaking bonus (before AWOP and the representative bonus). One record per crew
    and month, from its breaking gang."""
    monthly, crew_months, wage, wps = [], [], [], []
    for p in f.periods:
        facts = period_facts(p)
        gangs = {g["gang"]: g for g in facts["gangs"]}
        wp_name = {(w["section"], w["workplace"]): w for w in facts["workplaces"]}
        gt_of = facts["gang_types"]
        crew_gangs = defaultdict(list)
        for g in facts["gangs"]:
            if g["crew"] and g["gang_type"] in DIRECT_TYPES and f.sec_ok(g["section"]) and f.type_ok(g["gang_type"]):
                crew_gangs[(g["section"], g["crew"])].append(g["gang"])
        gang_crew = {gg: k for k, v in crew_gangs.items() for gg in v}
        wps_of = defaultdict(dict)
        for w in facts["gang_workplaces"]:
            wps_of[w["gang"]].setdefault(w["workplace"], w)

        # month totals over everything payroll / the calculation paid in scope (crews and in-direct participants)
        paid_safety = paid_prod = 0.0
        for key, paid in facts["emp_paid"].items():
            gang = key.split("|", 1)[1]
            if f.sec_ok(paid["section"]) and f.type_ok(gt_of.get(gang, UNMAPPED)):
                paid_safety += paid["safety"]
                paid_prod += paid["production"]
        lost_all = lost_indirect = 0.0
        per_crew = defaultdict(lambda: {"emps": set(), "paid": 0.0, "paid_prod": 0.0, "lost": 0.0, "rep": False,
                                        "topup": 0.0})
        per_wc = {}
        seen_paid = set()
        for x in facts["people"]:
            gt = gt_of.get(x["gang"], UNMAPPED)
            if not (f.sec_ok(x["section"]) and f.type_ok(gt)):
                continue
            lost = max(0.0, (x["breaking"] or 0) - (x["safety_base"] or 0)) if (x["breaking"] or 0) > 0 else 0.0
            if lost < 0.005:
                lost = 0.0
            lost_all += lost
            ck = gang_crew.get(x["gang"])
            if ck is None:
                lost_indirect += lost
                continue
            c = per_crew[ck]
            c["emps"].add(x["emp"])
            c["lost"] += lost
            c["topup"] += x["topup"] or 0
            c["rep"] = c["rep"] or (x["rep_ind"] not in ("", "0", None))
            pkey = f"{x['emp']}|{x['gang']}"
            paid = facts["emp_paid"].get(pkey)
            first = pkey not in seen_paid and paid is not None
            if first:
                seen_paid.add(pkey)
                c["paid"] += paid["safety"]
                c["paid_prod"] += paid["production"]
            wk = (ck, x["wagecode"] or "")
            w = per_wc.setdefault(wk, {"descr": x["wage_descr"] or "", "emps": set(), "paid": 0.0, "lost": 0.0, "rep": 0})
            w["emps"].add(x["emp"])
            w["lost"] += lost
            if first:
                w["paid"] += paid["safety"]
            if x["rep_ind"] not in ("", "0", None):
                w["rep"] += 1

        n_inc = dress_t = lti_t = lol_t = gc_t = 0
        crews_n = 0
        for ck, gl in crew_gangs.items():
            g = next((gangs[n] for n in gl if gangs[n]["gang_type"] == BREAKING), gangs[gl[0]])
            crews_n += 1
            ind = g["safety_ind"] if g["safety_ind"] not in ("", None) else "0"
            gc = g["gc_ind"] or ""
            dressings, ltis, lol, gcn = _incident_counts(ind, gc)
            inc = dressings + ltis + lol + gcn
            c = per_crew.get(ck, {"emps": set(), "paid": 0.0, "paid_prod": 0.0, "lost": 0.0, "rep": False, "topup": 0.0})
            wks = {}
            for n in gl:
                for wk, w in wps_of.get(n, {}).items():
                    wks.setdefault(wk, w)
            m2_by_type = defaultdict(float)
            for wk, w in wks.items():
                m2_by_type[(w["rate_type"] or "STOPING").upper()] += w["m2"] or 0.0
                pw = wp_name.get((ck[0], wk), {})
                wps.append({"period": p, "section": ck[0], "crew": ck[1], "wtype": (w["rate_type"] or "STOPING").upper(),
                            "workplace": wk, "name": pw.get("name") or "", "m2": round(w["m2"] or 0.0, 1),
                            "hit": bool(inc)})
            wtype = max(m2_by_type, key=m2_by_type.get) if m2_by_type else "STOPING"
            topup_lost = ((g["sweep_factor"] or 0) > 0 and (g["crew_safety_ind"] or "0") not in ("0", "")
                          and c["topup"] < 0.005)
            crew_months.append({
                "period": p, "section": ck[0], "crew": ck[1], "wtype": wtype, "rep": bool(c["rep"]),
                "ind": ind, "descr": g["safety_descr"] or "", "gc": gc or "", "gc_descr": g["gc_descr"] or "",
                "dress": dressings, "lti": ltis, "lol": lol, "gcn": gcn, "inc": inc,
                "pct": g["safety_pct"], "lost": round(c["lost"], 2), "paid": round(c["paid"], 2),
                "paid_prod": round(c["paid_prod"], 2), "people": len(c["emps"]), "m2": round(g["crew_m2"] or 0.0, 1),
                "topup_lost": bool(topup_lost)})
            n_inc += inc
            dress_t += dressings
            lti_t += ltis
            lol_t += lol
            gc_t += gcn
        for (ck, wc), w in per_wc.items():
            wage.append({"period": p, "section": ck[0], "crew": ck[1], "wc": wc, "descr": w["descr"],
                         "n": len(w["emps"]), "paid": round(w["paid"], 2), "lost": round(w["lost"], 2), "reps": w["rep"]})
        monthly.append({"period": p, "paid": round(paid_safety, 2), "paid_prod": round(paid_prod, 2),
                        "lost": round(lost_all, 2), "lost_indirect": round(lost_indirect, 2), "crews": crews_n,
                        "incidents": n_inc, "dress": dress_t, "lti": lti_t, "lol": lol_t, "gc": gc_t,
                        "partial": facts["partial"]})
    return {"periods": list(f.periods), "monthly": monthly, "crew_months": crew_months, "wage": wage, "workplaces": wps}


def period_performance(f):
    """Month-by-month figures for the Forecast tab (performance vs target). One row per month:
    actual m², breaking gangs with m², stope team people paid, stope team bonus (payroll) and the
    month's measuring shifts. Moab has no planned m² in the bonus system, so targets are typed in."""
    out = []
    for p in f.periods:
        s = _period_summary(f, p)
        ms = [r["ms"] for r in _labour_period(p)["measuring"] if r["ms"] and f.sec_ok(r["section"])]
        out.append({"period": p, "partial": s["partial"], "m2": s["m2"],
                    "breaking_gangs": s["breaking_gangs"], "people": s["employees"],
                    "bonus": s["bonus"], "production": s["production"], "safety": s["safety"],
                    "meas_shifts": sum(ms) / len(ms) if ms else None})
    return out


def forecast(f, horizon=6):
    """Linear trend x seasonal index (by calendar month) on monthly bonus and m².

    Uses every complete period up to the filter end (ignores the filter start so the model has
    enough history); partially paid periods are excluded from the fit.
    """
    hist = [_period_summary(f, p) for p in f.all_periods if p <= f.end]
    fit = [h for h in hist if not h["partial"]]
    result = {"history": [{"period": h["period"], "bonus": h["bonus"], "m2": h["m2"],
                           "partial": h["partial"]} for h in hist]}
    if len(fit) < 12:
        result["error"] = "Need at least 12 complete periods"
        return result

    def month_idx(p):
        return int(p[:4]) * 12 + int(p[4:]) - 1

    def model(key):
        xs = [month_idx(h["period"]) for h in fit]
        ys = [h[key] for h in fit]
        n = len(xs)
        mx, my = sum(xs) / n, sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in xs)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0
        icpt = my - slope * mx
        ratios = defaultdict(list)
        for x, y in zip(xs, ys):
            t = icpt + slope * x
            if t > 0:
                ratios[x % 12].append(y / t)
        season = {m: (sum(v) / len(v)) for m, v in ratios.items()}
        norm = sum(season.values()) / len(season) if season else 1
        season = {m: v / norm for m, v in season.items()}
        resid = [y - (icpt + slope * x) * season.get(x % 12, 1) for x, y in zip(xs, ys)]
        sd = statistics.pstdev(resid) if len(resid) > 1 else 0
        return slope, icpt, season, sd

    last = month_idx(hist[-1]["period"])
    proj = []
    models = {k: model(k) for k in ("bonus", "m2")}
    for i in range(1, horizon + 1):
        x = last + i
        row = {"period": f"{x // 12}{x % 12 + 1:02d}"}
        for k, (slope, icpt, season, sd) in models.items():
            v = (icpt + slope * x) * season.get(x % 12, 1)
            row[k], row[k + "_lo"], row[k + "_hi"] = v, v - 1.96 * sd, v + 1.96 * sd
        proj.append(row)
    result["forecast"] = proj
    result["model"] = {k: {"slope_per_month": m[0], "season": m[2], "resid_sd": m[3]}
                       for k, m in models.items()}
    result["fit_periods"] = len(fit)
    return result


def gang_compare(f):
    """Gang Analysis -> Compare Gangs and Crew Ranking: one record per breaking crew and month ("crews"), per crew x
    month x gang type x wage code ("labour") and per crew x month x workplace ("workplaces"). The page picks the
    crews and adds the months up. A crew = its BREAKNET gang plus its CLEANNET gang (as in Labour Analysis);
    backfill crews are left out (policy 6.1.2.3). A crew name used in two sections gets the section added.

    m2 / adj_m2 / crew_lab: the breaking gang's crew m² (survey), bonus m² (× the workplace adjustment rate) and crew
    labour (crew shifts ÷ month shifts); adj_m2 ÷ crew_lab is the m² per man the breaking rate is looked up on.
    brk_ok: the breaking rate was above 0 (the crew reached the entry level).
    brk ... pen, safb, saf_rep: the crew's people's bonus parts from the calculation (system). safb = safety bonus
    before AWOP and the representative bonus; sweep_lost = sweepings bonus below the breaking bonus.
    paid_prod / paid_saf: payroll. Shifts from the shift register (worked, AWOP, sick, other)."""
    lab = crew_labour(f)
    out = {}
    for c in lab["crews"]:
        out[(c["period"], c["section"], c["crew"])] = {
            "period": c["period"], "section": c["section"], "crew": c["crew"], "labour": c["lab_t"],
            "lab_b": c["lab_b"], "lab_c": c["lab_c"], "people": 0, "people_b": 0, "people_c": 0,
            "worked": 0.0, "avail": 0.0, "awop": 0.0, "sick": 0.0, "paid_prod": 0.0, "paid_saf": 0.0}
    labour_rows = []
    for r in lab["people"]:
        o = out.get((r["period"], r["section"], r["crew"]))
        if not o:
            continue
        o["people"] += r["employees"]
        o["people_b" if r["gang_type"] == BREAKING else "people_c"] += r["employees"]
        o["worked"] += r["worked"]
        o["avail"] += r["avail"]
        o["awop"] += r["awop_shifts"]
        o["sick"] += r["sick"]
        o["paid_prod"] += r["production"]
        o["paid_saf"] += r["safety"]
        labour_rows.append({"period": r["period"], "section": r["section"], "crew": r["crew"],
                            "gtype": "Breaking" if r["gang_type"] == BREAKING else "Cleaning",
                            "wc": r["wagecode"], "descr": r["descr"], "n": r["employees"],
                            "shifts": round(r["worked"], 1), "paid": round(r["production"] + r["safety"], 2)})
    parts = ("brk", "sweep", "fa", "topup", "awop_r", "pen", "prod", "safb", "saf", "saf_rep", "sweep_lost")
    wps = []
    for p in f.periods:
        facts = period_facts(p)
        wp_name = {(w["section"], w["workplace"]): w.get("name") or "" for w in facts["workplaces"]}
        gwp = defaultdict(list)
        for w in facts["gang_workplaces"]:
            gwp[w["gang"]].append(w)
        crew_of = {}
        for g in facts["gangs"]:
            k = (p, g["section"], g["crew"])
            if k not in out or g["gang_type"] not in (BREAKING, CLEANING):
                continue
            crew_of[g["gang"]] = k
            o = out[k]
            if g["gang_type"] == CLEANING:
                o.setdefault("clean", set()).add(g["gang"])
                continue
            if "m2" in o:
                continue
            ind = g["safety_ind"] if g["safety_ind"] not in ("", None) else "0"
            dress, lti, lol, gcn = _incident_counts(ind, g["gc_ind"] or "")
            o.update(gang=g["gang"], m2=g["crew_m2"] or 0.0, adj_m2=g["adj_m2"] or 0.0,
                     crew_lab=(g["crew_shifts"] or 0) / g["month_shifts"] if g["month_shifts"] else 0.0,
                     brk_ok=(g["break_rate"] or 0) > 0, dress=dress, lti=lti, lol=lol, gcn=gcn, ind=ind,
                     **{x: 0.0 for x in parts})
            seen = set()
            for w in gwp.get(g["gang"], []):
                if w["workplace"] in seen:
                    continue
                seen.add(w["workplace"])
                wps.append({"period": p, "section": g["section"], "crew": g["crew"], "workplace": w["workplace"],
                            "name": w.get("name") or wp_name.get((g["section"], w["workplace"]), ""),
                            "wtype": (w["rate_type"] or "STOPING").upper(),
                            "pre": round(w["m2"] or 0.0, 1), "adj": round(w["adj_m2"] or 0.0, 1)})
        for x in facts["people"]:
            k = crew_of.get(x["gang"])
            if k is None or "m2" not in out[k]:
                continue
            o, b = out[k], x["breaking"] or 0.0
            o["brk"] += b
            o["sweep"] += x["sweepings"] or 0.0
            o["fa"] += x["face_advance"] or 0.0
            o["topup"] += x["topup"] or 0.0
            o["awop_r"] += (x["awop_prod"] or 0) + (x["awop_fa"] or 0) + (x["awop_topup"] or 0)
            o["prod"] += x["production"] or 0.0
            o["pen"] += x["penalty"] or 0.0
            o["safb"] += x["safety_base"] or 0.0
            o["saf"] += x["safety"] or 0.0
            o["saf_rep"] += x["safety_rep"] or 0.0
            o["sweep_lost"] += max(0.0, b - (x["sweepings"] or 0.0))
    rows = [o for o in out.values() if "m2" in o]
    # a crew name used in more than one section: add the section so every crew is one line
    secs = defaultdict(set)
    for o in rows:
        secs[o["crew"]].add(o["section"])
    label = {(s, c): (c if len(ss) == 1 else f"{c} ({s})") for c, ss in secs.items() for s in ss}
    for o in rows:
        o["clean_gang"] = ", ".join(sorted(o.pop("clean", ())))
        o["crew"] = label[(o["section"], o["crew"])]
    for r in labour_rows + wps:
        r["crew"] = label.get((r["section"], r["crew"]), r["crew"])
    rnd = lambda d: {k: (round(v, 3) if isinstance(v, float) else v) for k, v in d.items()}
    rows = sorted((rnd(o) for o in rows), key=lambda r: (r["period"], r["section"], r["crew"]))
    keep = {(r["period"], r["crew"]) for r in rows}
    return {"crews": rows, "labour": [r for r in labour_rows if (r["period"], r["crew"]) in keep],
            "workplaces": [w for w in wps if (w["period"], w["crew"]) in keep],
            "periods": list(f.periods), "period_labels": {p: _plabel(p) for p in f.periods}}


def _plabel(p):
    return ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[int(p[4:]) - 1] + "-" + p[2:4]
