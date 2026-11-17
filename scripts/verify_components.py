"""The calc-engine identities the dashboard's component split relies on, checked on every record:

  EMPLOYEESTOPETEAMBONUS   (KA) = EMPLOYEEBREAKBONUS + EMPLOYEESWEEPINGBONUS + EMPLOYEEAWOPPENALTY + EMPLOYEEPENALTY
  EMPLOYEEFINALFACEADBONUS (52) = EMPLOYEEFACEADBONUS + EMPLOYEEFACEADAWOPPENALTY
  EMPLOYEEFINALTOPUPBONUS  (HM) = EMPLOYEETOPUPBONUS + EMPLOYEETOPUPAWOPPENALTY
  EMPLOYEEFINALSAFETYBONUS (71) = EMPLOYEESAFETYBONUS + EMPLOYEESAFETYREPBONUS + EMPLOYEESAFETYAWOPPENALTY

Usage: .venv\\Scripts\\python scripts\\verify_components.py [period ...]   (default: all periods)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from web import queries  # noqa: E402

IDS = {
    "KA": ("EMPLOYEESTOPETEAMBONUS", ["EMPLOYEEBREAKBONUS", "EMPLOYEESWEEPINGBONUS", "EMPLOYEEAWOPPENALTY", "EMPLOYEEPENALTY"]),
    "52": ("EMPLOYEEFINALFACEADBONUS", ["EMPLOYEEFACEADBONUS", "EMPLOYEEFACEADAWOPPENALTY"]),
    "HM": ("EMPLOYEEFINALTOPUPBONUS", ["EMPLOYEETOPUPBONUS", "EMPLOYEETOPUPAWOPPENALTY"]),
    "71": ("EMPLOYEEFINALSAFETYBONUS", ["EMPLOYEESAFETYBONUS", "EMPLOYEESAFETYREPBONUS", "EMPLOYEESAFETYAWOPPENALTY"]),
}
bad_periods = 0
ps = sys.argv[1:] or queries.periods()
for p in ps:
    t = f"PARTICIPANTSEARN{p}"
    n = queries._num0
    sel = ", ".join(f"SUM(CASE WHEN ABS({n(t, tot)} - ({' + '.join(n(t, c) for c in parts)})) > 0.02 THEN 1 ELSE 0 END) AS f{code}"
                    for code, (tot, parts) in IDS.items())
    r = queries.rows(f"SELECT COUNT(*) AS n, {sel} FROM {t}")[0]
    fails = {code: r[f"f{code}"] for code in IDS if r[f"f{code}"]}
    bad_periods += bool(fails)
    print(f"{p}: {r['n']:>5} records  " + ("OK" if not fails else f"FAILURES {fails}"))
print(f"\n{len(ps) - bad_periods}/{len(ps)} periods: every record adds up")
