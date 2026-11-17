"""Payroll vs the iCalc calculation, per employee and code.

PAYROLL (TABLENAME = PARTICIPANTSEARN, recoveries excluded) per employee for codes KA, 52, HM and 71 against
PARTICIPANTSEARN<P>: EMPLOYEESTOPETEAMBONUS, EMPLOYEEFINALFACEADBONUS, EMPLOYEEFINALTOPUPBONUS, EMPLOYEEFINALSAFETYBONUS.
Differences mean the calculation was re-run after payment (the dashboard always shows payroll).

Usage: .venv\\Scripts\\python scripts\\verify_payroll_vs_calc.py 202609 202608 ...   (default: the last 6 periods)
"""
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from web import queries  # noqa: E402

CALC = {"KA": "EMPLOYEESTOPETEAMBONUS", "52": "EMPLOYEEFINALFACEADBONUS", "HM": "EMPLOYEEFINALTOPUPBONUS",
        "71": "EMPLOYEEFINALSAFETYBONUS"}

for p in sys.argv[1:] or queries.periods()[-6:]:
    pay = defaultdict(float)
    for r in queries.rows("""SELECT RTRIM(EMPLOYEE_NO) AS e, RTRIM(EARNINGSCODE) AS c, SUM(TRY_CAST(EARNINGSVALUE AS float)) AS v
                             FROM PAYROLL WHERE RTRIM(PERIOD) = :p AND RTRIM(TABLENAME) = 'PARTICIPANTSEARN'
                               AND GANG NOT LIKE 'RECOVERY%' GROUP BY EMPLOYEE_NO, EARNINGSCODE""", p=p):
        pay[(r["e"], r["c"])] += r["v"] or 0
    t = f"PARTICIPANTSEARN{p}"
    calc = defaultdict(float)
    sel = ", ".join(f"SUM({queries._num0(t, col)}) AS c{code}" for code, col in CALC.items())
    for r in queries.rows(f"SELECT RTRIM(EMPLOYEE_NO) AS e, {sel} FROM {t} GROUP BY EMPLOYEE_NO"):
        for code in CALC:
            calc[(r["e"], code)] += r[f"c{code}"] or 0
    line = []
    for code in CALC:
        emps = {e for (e, c) in set(pay) | set(calc) if c == code}
        mis = [e for e in emps if abs(pay[(e, code)] - calc[(e, code)]) > 0.02]
        line.append(f"{code}: paid {sum(pay[(e, code)] for e in emps):>13,.2f} calc {sum(calc[(e, code)] for e in emps):>13,.2f} "
                    f"({len(mis)} of {len(emps)} differ)")
    print(p, " | ".join(line))
