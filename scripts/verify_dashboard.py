"""Reconcile the dashboard's numbers (web/queries.py) against raw SQL written independently here.

For every period:
  1. Conservation: the dashboard's stope team bonus (all sections, all gang types) + excluded (unmapped)
     == all stope team payroll (PAYROLL, TABLENAME = PARTICIPANTSEARN, recoveries excluded), to the cent,
     total and per section, production (KA + 52 + HM) and safety (71) separately.
  2. Survey m² per section (MAX WPTOTALM2 per section + workplace) == the dashboard's m².
  3. Calc-engine parts add up to the production bonus, and "Who earned what" counts every breaking crew.

Usage: .venv\\Scripts\\python scripts\\verify_dashboard.py [period ...]   (default: all periods)
"""
import sys
from collections import defaultdict
from pathlib import Path

import pyodbc

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import settings  # noqa: E402
from web import queries  # noqa: E402

conn = pyodbc.connect(settings.odbc_connection_string())
cur = conn.cursor()


def raw_payroll(p):
    cur.execute("""SELECT RTRIM(SECTION), RTRIM(EARNINGSCODE), SUM(TRY_CAST(EARNINGSVALUE AS float)) FROM PAYROLL
                   WHERE RTRIM(PERIOD) = ? AND RTRIM(TABLENAME) = 'PARTICIPANTSEARN' AND GANG NOT LIKE 'RECOVERY%'
                   GROUP BY SECTION, EARNINGSCODE""", p)
    out = defaultdict(lambda: {"production": 0.0, "safety": 0.0})
    for sec, code, v in cur.fetchall():
        out[sec]["safety" if code == "71" else "production"] += v or 0
    return out


def raw_m2(p):
    cur.execute(f"""SELECT s, SUM(m2) FROM (SELECT RTRIM(SECTION) s, RTRIM(WORKPLACE) w, MAX(TRY_CAST(WPTOTALM2 AS float)) m2
                    FROM PRODUCTIONEARN{p} GROUP BY RTRIM(SECTION), RTRIM(WORKPLACE)) x GROUP BY s""")
    return {s: v or 0 for s, v in cur.fetchall()}


ps = sys.argv[1:] or queries.periods()
fails = 0
for p in ps:
    f = queries.Filters(p, p)
    k = queries.kpis(f)["current"]
    pay = raw_payroll(p)
    tot = {c: sum(v[c] for v in pay.values()) for c in ("production", "safety")}
    errs = []
    if abs(k["production"] + k["safety"] + k["excluded_other"] - tot["production"] - tot["safety"]) > 0.01:
        errs.append(f"total {k['production'] + k['safety'] + k['excluded_other']:.2f} vs raw {tot['production'] + tot['safety']:.2f}")
    if k["excluded_other"]:
        errs.append(f"unmapped R{k['excluded_other']:.2f}")
    for sec, v in pay.items():
        ks = queries.kpis(queries.Filters(p, p, [sec]))["current"]
        for c in ("production", "safety"):
            if abs(ks[c] - v[c]) > 0.01:
                errs.append(f"{sec} {c} {ks[c]:.2f} vs raw {v[c]:.2f}")
    m2 = raw_m2(p)
    if abs(k["m2"] - sum(m2.values())) > 0.01:
        errs.append(f"m2 {k['m2']} vs raw {sum(m2.values())}")
    comp = queries.bonus_analysis(f)["composition"]
    parts = sum(comp[x] for x in ("breaking", "sweepings", "face_advance", "topup", "awop", "penalty"))
    if abs(parts - comp["production"]) > 0.05:
        errs.append(f"parts {parts:.2f} vs production {comp['production']:.2f}")
    o = queries.bonus_outcomes(f)
    for c in o["components"]:
        if sum(r["people"] for r in c["rows"]) != o["total_people"]:
            errs.append(f"outcome {c['component']} does not cover every crew")
    fails += bool(errs)
    print(f"{p}  bonus R{k['bonus']:>14,.2f}  m² {k['m2']:>9,.0f}  " + ("OK" if not errs else "FAIL: " + "; ".join(errs)))
print(f"\n{len(ps) - fails}/{len(ps)} periods reconcile")
