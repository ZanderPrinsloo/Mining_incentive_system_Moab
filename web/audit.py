"""Audit Pack: an Excel workbook that shows how every dashboard value was worked out.

For the filters on screen, each value gets one column with:
  1. What the value is
  2. Value                         (what the dashboard shows)
  3. Source table(s)
  4. Columns used
  5. Explanation                   (how it was worked out, in plain words)
  6. SQL to check it yourself      (run after the 'SQL Setup' sheet, in SSMS on the bonus database)
  7. SQL result at export          (this program ran that SQL when the pack was made)
  8. Matches?                      (Excel formula comparing rows 2 and 7)

The 'SQL Setup' script builds temporary tables (#gt, #raw, #pay, #m2, #gangs, #participants) with the
same rules the dashboard uses (see docs/data_model.md). The short per-value queries select from them.
Moab Khotsong: only the stope team participants' payroll (TABLENAME = PARTICIPANTSEARN) is read; MinersEarn is excluded.
"""
import io
from datetime import datetime

import pyodbc
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from config import settings
from web import queries

FONT = "Arial"
NAVY, GOLD, GREY = "1A2744", "D4A017", "F2F4F7"
ROW_LABELS = ["What the value is", "Value", "Source table(s)", "Columns used",
              "Explanation (how the value was worked out)", "SQL to check it yourself",
              "SQL result at export", "Matches?"]
ALIAS_SQL = "CASE WHEN RTRIM(GANGTYPE) = 'ANCILLARY' THEN 'EQUIPPING' ELSE RTRIM(GANGTYPE) END"


def _q(items):
    return ", ".join("'" + str(i).replace("'", "''") + "'" for i in items)


# ---------------------------------------------------------------- SQL Setup script

PART_TEXT = ["BUSSUNIT", "MININGTYPE", "BONUSTYPE", "SECTION", "PERIOD", "CREW", "GANG", "EMPLOYEE_NO", "WAGECODE",
             "WAGE_DESCRIPTION", "PROCESSCODE", "EMPLOYEETYPE", "GANGTYPE", "SAFETYREP_IND", "EMPLOYEEPENALTYIND"]
PART_NUM = ["MONTHSHIFTS", "SHIFTSWORKED", "AWOP_SHIFTS", "EMPLOYEEAWOPPERCENTAGE", "EMPLOYEETLRATE", "EMPLOYEEDESIGNATIONRATE",
            "EMPLOYEESAFETYREPRATE", "EMPLOYEEBREAKBONUS", "EMPLOYEESWEEPINGBONUS", "EMPLOYEEAWOPPENALTY", "EMPLOYEEPENALTY",
            "EMPLOYEESTOPETEAMBONUS", "EMPLOYEEFACEADBONUS", "EMPLOYEEFACEADAWOPPENALTY", "EMPLOYEEFINALFACEADBONUS",
            "EMPLOYEETOPUPBONUS", "EMPLOYEETOPUPAWOPPENALTY", "EMPLOYEEFINALTOPUPBONUS", "EMPLOYEESAFETYBONUS",
            "EMPLOYEESAFETYREPBONUS", "EMPLOYEESAFETYAWOPPENALTY", "EMPLOYEEFINALSAFETYBONUS"]
BONUS_COLS = queries.CALC_BONUS


def _columns(prefix):
    have = {}
    for r in queries.rows("""SELECT TABLE_NAME AS t, UPPER(COLUMN_NAME) AS c FROM INFORMATION_SCHEMA.COLUMNS
                             WHERE TABLE_NAME LIKE :p""", p=prefix + "2%"):
        have.setdefault(r["t"].upper(), set()).add(r["c"])
    return have


def participants_sql(periods):
    """#participants: PARTICIPANTSEARN<month> for every chosen month, one row per employee per gang.
    Older months lack some columns - those come through as NULL. Numbers are stored as text in the snapshots,
    so they are converted to float here."""
    have = _columns("PARTICIPANTSEARN")
    parts = []
    for p in periods:
        cols = have.get(f"PARTICIPANTSEARN{p}")
        if not cols:
            continue
        sel = [f"RTRIM({c}) AS {c}" if c in cols else f"CAST(NULL AS varchar(100)) AS {c}" for c in PART_TEXT]
        sel += [f"TRY_CAST({c} AS float) AS {c}" if c in cols else f"CAST(NULL AS float) AS {c}" for c in PART_NUM]
        cond = " OR ".join(f"TRY_CAST({c} AS float) <> 0" for c in BONUS_COLS if c in cols)
        parts.append(f"SELECT {', '.join(sel)}\n    FROM PARTICIPANTSEARN{p}\n"
                     f"    WHERE RTRIM(EMPLOYEETYPE) <> '1 - OFFICIALS' AND ({cond})")
    body = "\nUNION ALL\n".join(parts) if parts else "SELECT " + ", ".join(
        [f"CAST(NULL AS varchar(100)) AS {c}" for c in PART_TEXT] + [f"CAST(NULL AS float) AS {c}" for c in PART_NUM]) + " WHERE 1 = 0"
    return f"""
-- 6. #participants: the bonus calculation's employee rows (PARTICIPANTSEARN<month>) for the chosen months,
--    officials excluded, only people with a stope team (KA), face advance (52), top-up (HM) or safety (71) bonus.
--    Identities (every record): EMPLOYEESTOPETEAMBONUS = EMPLOYEEBREAKBONUS + EMPLOYEESWEEPINGBONUS + EMPLOYEEAWOPPENALTY + EMPLOYEEPENALTY;
--    EMPLOYEEFINALFACEADBONUS = EMPLOYEEFACEADBONUS + EMPLOYEEFACEADAWOPPENALTY; EMPLOYEEFINALTOPUPBONUS = EMPLOYEETOPUPBONUS + EMPLOYEETOPUPAWOPPENALTY;
--    EMPLOYEEFINALSAFETYBONUS = EMPLOYEESAFETYBONUS + EMPLOYEESAFETYREPBONUS + EMPLOYEESAFETYAWOPPENALTY.
--    Order for viewing: SELECT * FROM #participants ORDER BY PERIOD, CREW, GANG, GANGTYPE;
IF OBJECT_ID('tempdb..#participants') IS NOT NULL DROP TABLE #participants;
SELECT * INTO #participants FROM (
{body}
) x;
"""


def setup_sql(periods, participant_periods=None):
    """Script that builds the temporary tables every check query reads from."""
    slink = {r["t"].upper() for r in queries.rows("SELECT name AS t FROM sys.tables WHERE name LIKE 'SECTIONLINKINGEARN2%'")}
    gl = []
    for p in periods:
        gl.append(f"    UNION ALL SELECT '{p}', UPPER(RTRIM(GANG)), MAX({ALIAS_SQL}), 1 FROM GANGLINKEARN{p} GROUP BY UPPER(RTRIM(GANG))")
        if f"SECTIONLINKINGEARN{p}" in slink:
            gl.append(f"    UNION ALL SELECT '{p}', UPPER(RTRIM(GANG)), MAX({ALIAS_SQL}), 2 FROM SECTIONLINKINGEARN{p} GROUP BY UPPER(RTRIM(GANG))")
        gl.append(f"    UNION ALL SELECT '{p}', UPPER(RTRIM(GANG)), MAX({ALIAS_SQL}), 3 FROM PARTICIPANTSEARN{p} "
                  f"WHERE RTRIM(GANGTYPE) NOT IN ('-', '') GROUP BY UPPER(RTRIM(GANG))")
    hist = []
    for p in queries.periods():
        hist.append(f"    UNION ALL SELECT '{p}', UPPER(RTRIM(GANG)), MAX({ALIAS_SQL}), 4 FROM GANGLINKEARN{p} GROUP BY UPPER(RTRIM(GANG))")
        if f"SECTIONLINKINGEARN{p}" in slink:
            hist.append(f"    UNION ALL SELECT '{p}', UPPER(RTRIM(GANG)), MAX({ALIAS_SQL}), 5 FROM SECTIONLINKINGEARN{p} GROUP BY UPPER(RTRIM(GANG))")
    m2 = "\n    UNION ALL ".join(
        f"SELECT '{p}', RTRIM(SECTION), RTRIM(WORKPLACE), MAX(TRY_CAST(WPTOTALM2 AS float)), MAX(TRY_CAST(WPTOTALM2ADJ AS float)) "
        f"FROM PRODUCTIONEARN{p} GROUP BY RTRIM(SECTION), RTRIM(WORKPLACE)" for p in periods)
    gangs = "\n    UNION ALL ".join(
        f"SELECT '{p}', UPPER(RTRIM(g.GANG)), MAX(RTRIM(g.SECTION)), MAX({ALIAS_SQL.replace('GANGTYPE', 'g.GANGTYPE')}), "
        f"MAX(TRY_CAST(g.GANGTOTALSQM AS float)) FROM GANGLINKEARN{p} g GROUP BY UPPER(RTRIM(g.GANG))" for p in periods)
    return f"""-- Moab Khotsong Audit Pack: SQL Setup. Run this whole script first (SSMS, database {settings.DB_NAME}),
-- then run any value's check query in the same query window.
SET NOCOUNT ON;
IF OBJECT_ID('tempdb..#gt') IS NOT NULL DROP TABLE #gt;
IF OBJECT_ID('tempdb..#raw') IS NOT NULL DROP TABLE #raw;
IF OBJECT_ID('tempdb..#pay') IS NOT NULL DROP TABLE #pay;
IF OBJECT_ID('tempdb..#m2') IS NOT NULL DROP TABLE #m2;
IF OBJECT_ID('tempdb..#gangs') IS NOT NULL DROP TABLE #gangs;

-- 1. Gang -> gang type. Priority 1 = that month's gang-link table, 2 = that month's section-link table,
--    3 = the gang type on that month's participant rows, 4/5 = the gang-link / section-link table of the nearest month.
--    PARTICIPANTSEARN gives a gang that is not gang-linked the default type ANCILLARY; those paid gangs are the
--    section-linked in-direct participants (SECTIONLINKINGEARN: EQUIPPING), so ANCILLARY is shown as EQUIPPING.
SELECT PERIOD, GANG, GANGTYPE, PRIO,
       TRY_CAST(LEFT(PERIOD, 4) AS int) * 12 + TRY_CAST(RIGHT(PERIOD, 2) AS int) AS MONTHNO
INTO #gt FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS GANG,
           CAST(NULL AS varchar(50)) AS GANGTYPE, 0 AS PRIO WHERE 1 = 0
{chr(10).join(gl)}
{chr(10).join(hist)}
) x;

-- 2. Stope team payroll rows for the months, per employee / gang / code / sign. Only TABLENAME = 'PARTICIPANTSEARN'
--    (codes KA stope team, 52 face advance, HM top-up, 71 safety). MinersEarn (TABLENAME = 'MINERSEARN') is excluded.
SELECT RTRIM(PERIOD) AS PERIOD, RTRIM(SECTION) AS SECTION, RTRIM(GANG) AS GANG, RTRIM(EARNINGSCODE) AS CODE,
       RTRIM(EMPLOYEE_NO) AS EMP, RTRIM(EARNINGSSIGN) AS SIGN,
       SUM(TRY_CAST(EARNINGSVALUE AS float)) AS VALUE
INTO #raw FROM PAYROLL
WHERE RTRIM(PERIOD) IN ({_q(periods)}) AND RTRIM(TABLENAME) = 'PARTICIPANTSEARN'
GROUP BY PERIOD, SECTION, GANG, EARNINGSCODE, EMPLOYEE_NO, EARNINGSSIGN;

-- 3. Each payroll row with its kind and gang type.
--    KIND: 'recovery' = GANG starts with RECOVERY (repays an earlier month's overpayment, not this
--    month's bonus); 'gross' = positive send; 'correction' = negative send for this month.
--    Corrections on gang 'Dummy' and recoveries get the gang of the same employee's positive send
--    this month (same section + code first, then same section, then same code, then any; largest
--    send wins); failing that, the employee's gang in their latest earlier month.
SELECT r.PERIOD, r.SECTION, r.CODE, r.EMP, r.VALUE, k.KIND, g.RGANG,
       ISNULL(t.GANGTYPE, 'UNMAPPED') AS GANGTYPE,
       CASE WHEN r.CODE IN ('KA', '52', 'HM') THEN 'production'
            WHEN r.CODE = '71' THEN 'safety' ELSE 'other' END AS COMPONENT
INTO #pay
FROM #raw r
CROSS APPLY (SELECT CASE WHEN r.GANG LIKE 'RECOVERY%' THEN 'recovery'
                         WHEN r.SIGN = '+' THEN 'gross' ELSE 'correction' END AS KIND) k
OUTER APPLY (SELECT TOP 1 h.GANG FROM #raw h
             WHERE (r.GANG = 'Dummy' OR r.GANG LIKE 'RECOVERY%')
               AND h.PERIOD = r.PERIOD AND h.EMP = r.EMP AND h.SIGN = '+'
               AND h.GANG <> 'Dummy' AND h.GANG NOT LIKE 'RECOVERY%'
             ORDER BY CASE WHEN h.SECTION = r.SECTION AND h.CODE = r.CODE THEN 0
                           WHEN h.SECTION = r.SECTION THEN 1 WHEN h.CODE = r.CODE THEN 2 ELSE 3 END,
                      h.VALUE DESC) home
OUTER APPLY (SELECT TOP 1 MAX(RTRIM(p.GANG)) AS GANG FROM PAYROLL p
             WHERE (r.GANG = 'Dummy' OR r.GANG LIKE 'RECOVERY%') AND home.GANG IS NULL
               AND RTRIM(p.TABLENAME) = 'PARTICIPANTSEARN'
               AND RTRIM(p.EMPLOYEE_NO) = r.EMP AND RTRIM(p.PERIOD) < r.PERIOD AND RTRIM(p.EARNINGSSIGN) = '+'
               AND p.GANG NOT LIKE 'RECOVERY%' AND RTRIM(p.GANG) <> 'Dummy'
             GROUP BY RTRIM(p.PERIOD) ORDER BY RTRIM(p.PERIOD) DESC) prior
CROSS APPLY (SELECT UPPER(CASE WHEN r.GANG = 'Dummy' OR r.GANG LIKE 'RECOVERY%'
                               THEN COALESCE(home.GANG, prior.GANG, r.GANG) ELSE r.GANG END) AS RGANG) g
OUTER APPLY (SELECT TOP 1 x.GANGTYPE FROM #gt x
             WHERE x.GANG = g.RGANG AND (x.PERIOD = r.PERIOD OR x.PRIO >= 4)
             ORDER BY CASE WHEN x.PERIOD = r.PERIOD AND x.PRIO < 4 THEN 0 ELSE 1 END,
                      CASE WHEN x.PERIOD = r.PERIOD AND x.PRIO < 4 THEN x.PRIO ELSE 0 END,
                      ABS(x.MONTHNO - (TRY_CAST(LEFT(r.PERIOD, 4) AS int) * 12 + TRY_CAST(RIGHT(r.PERIOD, 2) AS int))),
                      x.MONTHNO DESC, x.PRIO) t;

-- 4. Actual m2: one value per section + workplace per month (PRODUCTIONEARN; a survey import is sometimes loaded twice,
--    identical rows, so MAX is taken as iCalc does).  M2 = WPTOTALM2 (stope + ledge m2, survey);
--    ADJ_M2 = WPTOTALM2ADJ (WPTOTALM2 x WPADJUSTMENTRATE: wide raise x3, pillar x1.5, winze x1.3/x1.5, below level x3 ...).
SELECT PERIOD, SECTION, WORKPLACE, M2, ADJ_M2 INTO #m2 FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS SECTION,
           CAST(NULL AS varchar(50)) AS WORKPLACE, CAST(NULL AS float) AS M2, CAST(NULL AS float) AS ADJ_M2 WHERE 1 = 0
    UNION ALL {m2}
) x;

-- 5. Gang-linked gangs per month: section, type and gang m2 (GANGTOTALSQM: the survey m2 of the gang's workplaces).
--    Moab's bonus system has no planned / target m2.
SELECT * INTO #gangs FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS GANG, CAST(NULL AS varchar(50)) AS SECTION,
           CAST(NULL AS varchar(50)) AS GANGTYPE, CAST(NULL AS float) AS GANG_M2 WHERE 1 = 0
    UNION ALL {gangs}
) x;
""" + participants_sql(participant_periods or periods)


# ---------------------------------------------------------------- check queries

def _where(periods, sections, types=None, *extra):
    w = [f"PERIOD IN ({_q(periods)})"]
    if sections:
        w.append(f"SECTION IN ({_q(sections)})")
    if types is not None:
        w.append(f"GANGTYPE IN ({_q(types)})")
    w.extend(extra)
    return " AND ".join(w)


def _bonus_sql(periods, sections, types, component=None, kind="earned"):
    extra = ["KIND = 'recovery'"] if kind == "recovery" else ["KIND <> 'recovery'"]
    if component:
        extra.append(f"COMPONENT = '{component}'")
    return f"SELECT ROUND(SUM(VALUE), 2) AS value FROM #pay WHERE {_where(periods, sections, types, *extra)};"


def _m2_sql(periods, sections, col="M2"):
    return f"SELECT ROUND(SUM({col}), 2) AS value FROM #m2 WHERE {_where(periods, sections)};"


# ---------------------------------------------------------------- workbook

class Sheet:
    """One sheet laid out as the agreed template: one column per value, rows 1-8 as ROW_LABELS."""

    def __init__(self, wb, title):
        self.ws = wb.create_sheet(title)
        self.col = 0

    def add(self, what, value, tables, columns, explanation, sql=None, sql_result=None, number_format="#,##0.00",
            formula_note=None):
        self.col += 1
        c = self.col
        ws = self.ws
        ws.cell(1, c, what)
        cell = ws.cell(2, c, value)
        cell.number_format = number_format
        if formula_note:
            cell.comment = Comment(formula_note, "Audit Pack")
        ws.cell(3, c, tables)
        ws.cell(4, c, columns)
        ws.cell(5, c, explanation)
        ws.cell(6, c, sql or "Worked out from the values in this sheet (see the Excel formula in row 2).")
        if sql is not None:
            r = ws.cell(7, c, sql_result)
            r.number_format = number_format
            letter = get_column_letter(c)
            ws.cell(8, c, f'=IF(ISNUMBER({letter}7),IF(ABS({letter}2-{letter}7)<=0.01,"YES","NO - check"),"n/a")')
        else:
            ws.cell(7, c, "—")
            ws.cell(8, c, "Formula")
        return get_column_letter(c)


def _style(ws, ncols):
    thin = Side(style="thin", color="C9CED8")
    for r in range(1, 9):
        for c in range(1, ncols + 1):
            cell = ws.cell(r, c)
            cell.font = Font(name=FONT, size=9)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            cell.border = Border(top=thin, bottom=thin, left=thin, right=thin)
            if r == 1:
                cell.font = Font(name=FONT, size=10, bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor=NAVY)
            elif r == 2:
                cell.font = Font(name=FONT, size=11, bold=True)
                cell.fill = PatternFill("solid", fgColor="FFF3CD")
            elif r == 6:
                cell.font = Font(name="Consolas", size=8)
                cell.fill = PatternFill("solid", fgColor=GREY)
            elif r == 8:
                cell.font = Font(name=FONT, size=10, bold=True)
    for c in range(1, ncols + 1):
        ws.column_dimensions[get_column_letter(c)].width = 46
    for r, h in {1: 32, 2: 22, 3: 40, 4: 70, 5: 150, 6: 110, 7: 20, 8: 18}.items():
        ws.row_dimensions[r].height = h
    ws.freeze_panes = "A2"


def build_audit_pack(f):
    periods = list(f.periods)
    prev_f = f.previous()
    prev_periods = list(prev_f.periods) if prev_f else []
    all_periods = sorted(set(periods) | set(prev_periods))
    sections = sorted(f.sections)
    types = sorted(t for t in queries.SCOPE if f.type_ok(t))
    scope = sorted(queries.SCOPE)

    setup = setup_sql(all_periods, participant_periods=periods) + labour_sql(periods, sections, types)
    conn = pyodbc.connect(settings.odbc_connection_string(), autocommit=True)
    cur = conn.cursor()
    cur.execute(setup)
    while cur.nextset():
        pass

    def run(sql):
        cur.execute(sql)
        row = cur.fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0

    k = queries.kpis(f)
    cur_k, prev_k = k["current"], k["previous"]
    n = len(periods)
    filt = (f"Months {periods[0]}–{periods[-1]} ({n}); sections: {', '.join(sections) or 'all'}; "
            f"gang types: {', '.join(types)}")
    plist = ", ".join(periods)

    wb = Workbook()
    readme = wb.active
    readme.title = "Read Me"

    # ── Headline values ──
    s = Sheet(wb, "Headline Values")
    PAY = ("PAYROLL rows with TABLENAME = PARTICIPANTSEARN (what payroll actually paid the stope team), with gang types from "
           "GANGLINKEARN<month>, SECTIONLINKINGEARN<month>, PARTICIPANTSEARN<month>")
    PAYCOLS = "PAYROLL: PERIOD, SECTION, GANG, EMPLOYEE_NO, EARNINGSCODE, EARNINGSSIGN, EARNINGSVALUE, TABLENAME; gang tables: GANG, GANGTYPE, PERIOD"
    BONUS_RULES = ("Recoveries (GANG starts with RECOVERY) are left out: they repay earlier months' overpayments. "
                   "Corrections booked on gang 'Dummy' are given the gang of the same employee's positive send that month. "
                   "Gang type comes from that month's gang-link table, else section-link table, else participant rows "
                   "(ANCILLARY shown as EQUIPPING), else the nearest month's gang-link / section-link table.")
    c_m2 = s.add("Total m² (survey)", cur_k["m2"], f"PRODUCTIONEARN<month> for months {plist}",
                 "SECTION, WORKPLACE, WPTOTALM2",
                 "Square metres measured by Survey (WPTOTALM2 = stope m² + ledge m²), one value per section and workplace per month "
                 "(the largest, because a survey import is sometimes loaded twice), added up over all workplaces and months. "
                 "m² is not split by gang type.",
                 _m2_sql(periods, sections), run(_m2_sql(periods, sections)), "#,##0.0")
    s.add("Adjusted m² (the m² the bonus is calculated on)", cur_k["adj_m2"], f"PRODUCTIONEARN<month> for months {plist}",
          "SECTION, WORKPLACE, WPTOTALM2ADJ",
          "WPTOTALM2ADJ = WPTOTALM2 × WPADJUSTMENTRATE (the difficult-mining factor on m²: wide raise ×3, pillar ×1.5, winze ×1.3 / ×1.5, "
          "shaft pillar ×1.3 / ×2, re-establishment ×3, below level ×3), added up the same way. Shown in the m² trend note.",
          _m2_sql(periods, sections, "ADJ_M2"), run(_m2_sql(periods, sections, "ADJ_M2")), "#,##0.0")
    c_prod = s.add("Production bonus paid (codes KA + 52 + HM)", cur_k["production"], PAY, PAYCOLS,
                   "Sum of EARNINGSVALUE for codes KA (stope team bonus: breaking + sweepings − AWOP − penalty form), 52 (crew face advance "
                   "bonus) and HM (top-up bonus) paid to the selected gang types: positive sends plus same-month corrections. " + BONUS_RULES,
                   _bonus_sql(periods, sections, types, "production"),
                   run(_bonus_sql(periods, sections, types, "production")))
    c_safe = s.add("Safety bonus paid (code 71)", cur_k["safety"], PAY, PAYCOLS,
                   "Sum of EARNINGSVALUE for code 71 (safety bonus incl. the safety representative bonus) paid to the selected gang types. " + BONUS_RULES,
                   _bonus_sql(periods, sections, types, "safety"), run(_bonus_sql(periods, sections, types, "safety")))
    c_bonus = s.add("Stope Team Bonus (dashboard card)", f"={c_prod}2+{c_safe}2", PAY, PAYCOLS,
                    "Production bonus + safety bonus (the two columns to the left). The SQL adds up both in one go.",
                    _bonus_sql(periods, sections, types), run(_bonus_sql(periods, sections, types)),
                    formula_note="Formula: production + safety")
    s.add("Recoveries held back (not part of the bonus)", cur_k["recoveries"], PAY, PAYCOLS,
          "Rows whose GANG starts with RECOVERY: money held back from people's pay this month to repay earlier "
          "overpayments. Attributed to the employee's gang this month (else their latest earlier gang).",
          _bonus_sql(periods, sections, types, kind="recovery"),
          run(_bonus_sql(periods, sections, types, kind="recovery")))
    other_sql = (f"SELECT ROUND(SUM(VALUE), 2) AS value FROM #pay WHERE "
                 f"{_where(periods, sections, None, "KIND <> 'recovery'", f'GANGTYPE NOT IN ({_q(scope)})')};")
    s.add("Excluded: stope team payroll on gangs without a known gang type", cur_k["excluded_other"], PAY, PAYCOLS,
          "Stope team payroll whose gang is not found in any gang-link, section-link or participant table (gang type UNMAPPED). "
          "Shown on the dashboard as a note only.",
          other_sql, run(other_sql))
    miners_sql = ("SELECT ROUND(SUM(TRY_CAST(EARNINGSVALUE AS float)), 2) AS value FROM PAYROLL "
                  f"WHERE RTRIM(TABLENAME) = 'MINERSEARN' AND GANG NOT LIKE 'RECOVERY%' AND RTRIM(PERIOD) IN ({_q(periods)})"
                  + (f" AND RTRIM(SECTION) IN ({_q(sections)})" if sections else "") + ";")
    s.add("Excluded: stoping miners (PAYROLL rows with TABLENAME = MINERSEARN)", cur_k["excluded_miners"], "PAYROLL",
          "TABLENAME, PERIOD, SECTION, GANG, EARNINGSVALUE",
          "The stoping miners' own scheme: every MINERSEARN payroll row of the months, corrections included, recoveries "
          "left out. Never part of the stope team bonus; shown on the dashboard as a note only, as at the other Harmony mines.",
          miners_sql, run(miners_sql))
    gang_sql = (f"SELECT ROUND(COUNT(*) * 1.0 / {n}, 4) AS value FROM #gangs WHERE "
                f"{_where(periods, sections, types)};")
    s.add("Gang count / month", cur_k["gangs"], f"GANGLINKEARN<month> for months {plist}", "GANG, SECTION, GANGTYPE",
          "Number of gang-linked gangs of the selected types, counted each month, averaged over the months.",
          gang_sql, run(gang_sql), "#,##0.0")
    brk_sql = (f"SELECT ROUND(COUNT(*) * 1.0 / {n}, 4) AS value FROM #gangs WHERE "
               f"{_where(periods, sections, ['BREAKNET'], 'GANG_M2 > 0')};")
    c_brk = s.add("Breaking gangs / month (with m²)", cur_k["breaking_gangs"], f"GANGLINKEARN<month> for months {plist}",
                  "GANG, SECTION, GANGTYPE, GANGTOTALSQM",
                  "Breaking gangs (GANGTYPE BREAKNET) that were credited with some m² (GANGTOTALSQM > 0), counted each month and averaged.",
                  brk_sql, run(brk_sql), "#,##0.0")
    s.add("Avg m² / breaking gang", f"=({c_m2}2/{n})/{c_brk}2", "From the columns in this sheet", "—",
          f"(Total m² ÷ {n} months) ÷ breaking gangs per month.", number_format="#,##0.0",
          formula_note="Formula: (Total m2 / months) / breaking gangs per month")
    s.add("R / m²", f"={c_bonus}2/{c_m2}2", "From the columns in this sheet", "—",
          "Stope Team Bonus ÷ Total m².", formula_note="Formula: Stope Team Bonus / Total m2")
    s.add("Periods", n, "PAYROLL + the monthly snapshot tables", "PERIOD",
          f"Months in the selected range: {plist}. A month counts once payroll has paid the stope team something for it and its "
          "participant, gang-link and production tables exist (202010 onwards: the first month with every component column)."
          + (f" Partially paid: {', '.join(cur_k['partial_periods'])}." if cur_k["partial_periods"] else ""),
          number_format="0")
    if prev_k:
        pp = ", ".join(prev_periods)
        p_m2 = s.add(f"Total m² — previous window ({prev_periods[0]}–{prev_periods[-1]})", prev_k["m2"],
                     "PRODUCTIONEARN<month>", "SECTION, WORKPLACE, WPTOTALM2",
                     f"Same as Total m², for the {len(prev_periods)} months before the selected range ({pp}). Used for the % change on the card.",
                     _m2_sql(prev_periods, sections), run(_m2_sql(prev_periods, sections)), "#,##0.0")
        s.add("Total m² — change vs previous window", f"={c_m2}2/{p_m2}2-1", "From the columns in this sheet", "—",
              "Total m² ÷ previous window's m² − 1 (the % under the Total m² card).", number_format="0.0%",
              formula_note="Formula: current / previous - 1")
        p_bonus = s.add(f"Stope Team Bonus — previous window ({prev_periods[0]}–{prev_periods[-1]})", prev_k["bonus"], PAY, PAYCOLS,
                        "Same as Stope Team Bonus, for the previous window. " + BONUS_RULES,
                        _bonus_sql(prev_periods, sections, types), run(_bonus_sql(prev_periods, sections, types)))
        s.add("Stope Team Bonus — change vs previous window", f"={c_bonus}2/{p_bonus}2-1", "From the columns in this sheet", "—",
              "Stope Team Bonus ÷ previous window's bonus − 1 (the % under the bonus card).", number_format="0.0%",
              formula_note="Formula: current / previous - 1")
        s.add("R / m² — previous window", f"={p_bonus}2/{p_m2}2", "From the columns in this sheet", "—",
              "Previous window's bonus ÷ previous window's m².", formula_note="Formula: previous bonus / previous m2")
    _style(s.ws, s.col)

    # ── By section ──
    s = Sheet(wb, "By Section")
    secs = sections or sorted({w["section"] for p in periods for w in queries.period_facts(p)["workplaces"]})
    for sec in secs:
        sf = queries.Filters(f.start, f.end, [sec], f.gang_types)
        sk = queries.kpis(sf)["current"]
        cm = s.add(f"{sec}: m²", sk["m2"], "PRODUCTIONEARN<month>", "SECTION, WORKPLACE, WPTOTALM2",
                   f"Actual m² for section {sec} (largest WPTOTALM2 per workplace per month, added up).",
                   _m2_sql(periods, [sec]), run(_m2_sql(periods, [sec])), "#,##0.0")
        cp = s.add(f"{sec}: production bonus (KA + 52 + HM)", sk["production"], PAY, PAYCOLS,
                   f"Codes KA + 52 + HM paid under section {sec} (PAYROLL.SECTION) to the selected gang types. " + BONUS_RULES,
                   _bonus_sql(periods, [sec], types, "production"), run(_bonus_sql(periods, [sec], types, "production")))
        cs = s.add(f"{sec}: safety bonus (71)", sk["safety"], PAY, PAYCOLS,
                   f"Code 71 paid under section {sec} to the selected gang types.",
                   _bonus_sql(periods, [sec], types, "safety"), run(_bonus_sql(periods, [sec], types, "safety")))
        cb = s.add(f"{sec}: total bonus", f"={cp}2+{cs}2", PAY, PAYCOLS, "Production + safety for the section.",
                   _bonus_sql(periods, [sec], types), run(_bonus_sql(periods, [sec], types)),
                   formula_note="Formula: production + safety")
        s.add(f"{sec}: R / m²", f"=IF({cm}2=0,0,{cb}2/{cm}2)", "From the columns in this sheet", "—",
              "Section bonus ÷ section m².", formula_note="Formula: total bonus / m2")
    _style(s.ws, s.col)

    # ── By gang type ──
    s = Sheet(wb, "By Gang Type")
    for t in types:
        tf = queries.Filters(f.start, f.end, f.sections, [t])
        tk = queries.kpis(tf)["current"]
        cp = s.add(f"{t}: production bonus (KA + 52 + HM)", tk["production"], PAY, PAYCOLS,
                   f"Codes KA + 52 + HM paid to gangs of type {t}. " + BONUS_RULES,
                   _bonus_sql(periods, sections, [t], "production"), run(_bonus_sql(periods, sections, [t], "production")))
        cs = s.add(f"{t}: safety bonus (71)", tk["safety"], PAY, PAYCOLS, f"Code 71 paid to gangs of type {t}.",
                   _bonus_sql(periods, sections, [t], "safety"), run(_bonus_sql(periods, sections, [t], "safety")))
        s.add(f"{t}: total bonus", f"={cp}2+{cs}2", PAY, PAYCOLS, "Production + safety for the gang type.",
              _bonus_sql(periods, sections, [t]), run(_bonus_sql(periods, sections, [t])),
              formula_note="Formula: production + safety")
    _style(s.ws, s.col)

    # ── By month ──
    s = Sheet(wb, "By Month")
    for p in periods:
        pk = queries.kpis(queries.Filters(p, p, f.sections, f.gang_types))["current"]
        note = " Partially paid: payroll is still sending this month." if pk["partial_periods"] else ""
        s.add(f"{p}: m²", pk["m2"], f"PRODUCTIONEARN{p}", "SECTION, WORKPLACE, WPTOTALM2",
              f"Actual m² for {p}." + note, _m2_sql([p], sections), run(_m2_sql([p], sections)), "#,##0.0")
        s.add(f"{p}: stope team bonus", pk["bonus"], PAY, PAYCOLS,
              f"Production (KA + 52 + HM) + safety (71) paid for {p} to the selected gang types." + note + " " + BONUS_RULES,
              _bonus_sql([p], sections, types), run(_bonus_sql([p], sections, types)))
    _style(s.ws, s.col)

    # ── Crew labour (Labour Analysis tab) ──
    add_labour_sheet(wb, f, periods, run)

    # ── SQL Setup (one line per row so long scripts fit) ──
    ss = wb.create_sheet("SQL Setup")
    ss["A1"] = "Copy all of column A (A3 down) into a new SSMS query window on the bonus database and run it once. " \
               "Then run any value's 'SQL to check it yourself' (row 6 of the other sheets) in the same window."
    ss["A1"].font = Font(name=FONT, size=10, bold=True)
    ss["A1"].alignment = Alignment(wrap_text=True)
    ss.row_dimensions[1].height = 30
    for i, line in enumerate(setup.splitlines(), start=3):
        cell = ss.cell(i, 1, line)
        cell.font = Font(name="Consolas", size=9)
    ss.column_dimensions["A"].width = 160

    # ── Read Me ──
    lines = [
        ("Moab Khotsong Stoping Analysis — Audit Pack", True),
        (f"Generated {datetime.now():%Y-%m-%d %H:%M} from database {settings.DB_NAME} on {settings.DB_SERVER}.", False),
        (f"Filters: {filt}.", False),
        ("Policy: MA_202507_STPTEAM_REV 04. Scope: stope team participants (breaking BREAKNET, cleaning CLEANNET, backfill BACKFILL "
         "and in-direct EQUIPPING gangs). Stope miners (MinersEarn) are excluded.", False),
        ("", False),
        ("What this is", True),
        ("Every value the dashboard shows for these filters, with where it comes from and how it was worked out, so it can be "
         "tested independently. Each value is one column. The rows are:", False),
    ] + [(f"   Row {i}: {label}" + {
        2: " — the number on the dashboard (yellow). Some are Excel formulas built from other columns; hover for the formula.",
        6: " — a query you can run yourself in SQL Server Management Studio.",
        7: " — the result of that query when this pack was made.",
        8: " — YES when row 2 and row 7 agree to within R0.01 (or 0.01 m²)."}.get(i, ""), False)
        for i, label in enumerate(ROW_LABELS, start=1)] + [
        ("", False),
        ("How to test", True),
        ("1. Open SQL Server Management Studio, connect to the bonus database and open a new query window.", False),
        ("2. Copy column A of the 'SQL Setup' sheet (from A3 down), paste it and run it. It builds temporary tables "
         "(#gt, #raw, #pay, #m2, #gangs, #participants, crew labour tables) that only exist in that window.", False),
        ("3. Copy any value's row-6 query, run it in the same window and compare with row 2.", False),
        ("4. To test the rules themselves, read the comments in the SQL Setup script: each rule (recoveries, corrections on gang "
         "'Dummy', gang-type look-up, duplicate survey rows) is written out there.", False),
        ("", False),
        ("Sheets", True),
        ("Headline Values — the KPI cards and the % changes. By Section — m² and bonus per section. By Gang Type — bonus per "
         "gang type. By Month — m² and bonus per month. Crew Labour — the Labour Analysis tab: labour, shifts, safety reps and "
         "bonus paid to the crews' people (SQL Setup steps 7 to 11). SQL Setup — the script to run first.", False),
        ("", False),
        ("Notes", True),
        ("• Bonus figures are what payroll actually paid (PAYROLL table), not the bonus calculation tables. The iCalc bonus system "
         "calculates; this program only reads and presents.", False),
        ("• m² is measured per workplace and cannot be split by gang type, so m² ignores the gang-type filter.", False),
        ("• The dashboard starts in 202010, the first month with every bonus component column.", False),
        ("• The SQL and the program follow the same rules but are written separately; row 8 shows they agree.", False),
    ]
    for i, (text, bold) in enumerate(lines, start=1):
        cell = readme.cell(i, 1, text)
        cell.font = Font(name=FONT, size=12 if i == 1 else 10, bold=bold, color=NAVY if bold else "000000")
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    readme.column_dimensions["A"].width = 140

    wb.calculation.fullCalcOnLoad = True
    conn.close()
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- crew labour (Labour Analysis tab)

LABOUR_TYPES = ("BREAKNET", "CLEANNET")


def labour_sql(periods, sections, types):
    """SQL Setup steps 7-11: the Labour Analysis tab's crew labour, built with the same rules as the program."""
    types = [t for t in LABOUR_TYPES if t in types]
    have = _columns("PARTICIPANTSEARN")
    gl = "\n    UNION ALL ".join(
        f"SELECT '{p}', UPPER(RTRIM(GANG)), MAX(RTRIM(SECTION)), MAX(RTRIM(GANGTYPE)), MAX(RTRIM(CREW)), "
        f"MAX(TRY_CAST(GANGSHIFTS AS float)) / NULLIF(MAX(TRY_CAST(MONTHSHIFTS AS float)), 0) FROM GANGLINKEARN{p} GROUP BY UPPER(RTRIM(GANG))"
        for p in periods)
    parts = []
    for p in periods:
        cols = have.get(f"PARTICIPANTSEARN{p}", set())
        nz = [f"ISNULL(TRY_CAST({c} AS float), 0) <> 0" for c in BONUS_COLS + ("EMPLOYEEBREAKBONUS",) if c in cols]
        paid = "ISNULL(TRY_CAST(SHIFTSWORKED AS float), 0)" if "SHIFTSWORKED" in cols else "0"
        rep = "CASE WHEN ISNULL(RTRIM(SAFETYREP_IND), '0') NOT IN ('', '0') THEN 1 ELSE 0 END" if "SAFETYREP_IND" in cols else "0"
        parts.append(f"SELECT '{p}', RTRIM(SECTION), UPPER(RTRIM(GANG)), RTRIM(EMPLOYEE_NO), {paid}, {rep} "
                     f"FROM PARTICIPANTSEARN{p} WHERE {' OR '.join(nz)}")
    days = sorted((c for c in queries._cols("BONUSSHIFTS") if c.startswith("DAY") and c[3:].isdigit()), key=lambda c: int(c[3:]))
    vals = ", ".join(f"({d})" for d in days)
    L = queries._sql_list
    known = queries.SICK_CODES + queries.OFF_CODES + queries.WORK_CODES + queries.AWOP_CODES
    cs = "COLLATE Latin1_General_CS_AS"
    sec_where = f" AND b.SECTION IN ({_q(sections)})" if sections else ""
    return f"""
-- 7. Crew labour: gangs per month with crew name and average labour = the gang's effective shifts (GANGSHIFTS)
--    ÷ the month's measuring shifts (MONTHSHIFTS). A crew = a breaking gang (BREAKNET) and the cleaning gang (CLEANNET)
--    with the same section and CREW (backfill crews are left out of the efficiency, policy 6.1.2.3).
IF OBJECT_ID('tempdb..#clg') IS NOT NULL DROP TABLE #clg;
IF OBJECT_ID('tempdb..#crewgang') IS NOT NULL DROP TABLE #crewgang;
IF OBJECT_ID('tempdb..#clp') IS NOT NULL DROP TABLE #clp;
IF OBJECT_ID('tempdb..#shf') IS NOT NULL DROP TABLE #shf;
IF OBJECT_ID('tempdb..#clpc') IS NOT NULL DROP TABLE #clpc;
SELECT * INTO #clg FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS GANG, CAST(NULL AS varchar(50)) AS SECTION,
           CAST(NULL AS varchar(50)) AS GANGTYPE, CAST(NULL AS varchar(80)) AS CREW, CAST(NULL AS float) AS LABOUR WHERE 1 = 0
    UNION ALL {gl}
) x;
SELECT g.* INTO #crewgang FROM #clg g
WHERE g.CREW IS NOT NULL AND g.CREW <> '' AND g.GANGTYPE IN ({_q(types) or "''"})
  AND EXISTS (SELECT 1 FROM #clg b WHERE b.PERIOD = g.PERIOD AND b.SECTION = g.SECTION AND b.CREW = g.CREW
              AND b.GANGTYPE = 'BREAKNET'{sec_where});

-- 8. #clp: the bonus calculation's people rows (PARTICIPANTSEARN) in the crews' gangs.
--    PAID = SHIFTSWORKED (the shifts the bonus was paid on), REP = 1 for a safety representative (SAFETYREP_IND).
SELECT x.*, cg.SECTION AS CRSEC, cg.CREW INTO #clp FROM (
    SELECT CAST(NULL AS varchar(6)) AS PERIOD, CAST(NULL AS varchar(50)) AS SECTION, CAST(NULL AS varchar(50)) AS GANG,
           CAST(NULL AS varchar(50)) AS EMP, CAST(NULL AS float) AS PAID, 0 AS REP WHERE 1 = 0
    UNION ALL {chr(10) + '    UNION ALL '.join(parts)}
) x JOIN #crewgang cg ON cg.PERIOD = x.PERIOD AND cg.GANG = x.GANG;

-- 9. #shf: the daily attendance register (BONUSSHIFTS) per month / section / gang / employee.
--    WORKED, EFF, AWOP = the register's SHIFTS_WORKED, EFF_SHIFTS, AWOP_SHIFTS. The day codes (ADTeam event status,
--    policy page 20, case-sensitive) give SICK ({' '.join(queries.SICK_CODES)}) and OTHER lost days = every code that
--    is not worked ({' '.join(queries.WORK_CODES)}), AWOP ({' '.join(queries.AWOP_CODES)}), sick, or rostered off ({' '.join(c or "''" for c in queries.OFF_CODES)}).
SELECT RTRIM(PERIOD) AS PERIOD, RTRIM(SECTION) AS SECTION, UPPER(RTRIM(GANG)) AS GANG, RTRIM(EMPLOYEE_NO) AS EMP,
       MAX(TRY_CAST(SHIFTS_WORKED AS float)) AS WORKED, MAX(TRY_CAST(EFF_SHIFTS AS float)) AS EFF,
       MAX(TRY_CAST(AWOP_SHIFTS AS float)) AS AWOP,
       SUM(CASE WHEN RTRIM(v.c) {cs} IN ({L(queries.SICK_CODES)}) THEN 1 ELSE 0 END) AS SICK,
       SUM(CASE WHEN v.c IS NOT NULL AND RTRIM(v.c) {cs} NOT IN ({L(known)}) THEN 1 ELSE 0 END) AS OTHER
INTO #shf FROM BONUSSHIFTS b CROSS APPLY (VALUES {vals}) v(c)
WHERE RTRIM(PERIOD) IN ({_q(periods)})
GROUP BY RTRIM(PERIOD), RTRIM(SECTION), UPPER(RTRIM(GANG)), RTRIM(EMPLOYEE_NO);

-- 10. #clpc: one row per person per crew per month. Each calc row is matched to the register row of the same gang
--     (same section first, else the section with the most shifts worked). Shifts worked / effective are added over
--     the matched rows; AWOP, sick and other days are taken once (largest). A person with no matched row gets their
--     month in their section, shared over their crews in that section in proportion to the paid shifts.
;WITH m AS (
    SELECT DISTINCT c.PERIOD, c.CRSEC, c.CREW, c.EMP, s.SECTION AS MSEC, s.GANG AS MGANG, s.WORKED, s.EFF, s.AWOP, s.SICK, s.OTHER
    FROM #clp c CROSS APPLY (SELECT TOP 1 * FROM #shf s WHERE s.PERIOD = c.PERIOD AND s.GANG = c.GANG AND s.EMP = c.EMP
                             ORDER BY CASE WHEN s.SECTION = c.SECTION THEN 0 ELSE 1 END, ISNULL(s.WORKED, 0) DESC, s.SECTION) s),
pc AS (
    SELECT PERIOD, CRSEC, CREW, EMP, MIN(SECTION) AS PSEC, MAX(PAID) AS PAID, MAX(REP) AS REP
    FROM #clp GROUP BY PERIOD, CRSEC, CREW, EMP),
mt AS (
    SELECT PERIOD, CRSEC, CREW, EMP, SUM(ISNULL(WORKED, 0)) AS WORKED, SUM(ISNULL(EFF, 0)) AS EFF,
           MAX(ISNULL(AWOP, 0)) AS AWOP, MAX(SICK) AS SICK, MAX(OTHER) AS OTHER
    FROM m GROUP BY PERIOD, CRSEC, CREW, EMP),
sec AS (
    SELECT PERIOD, SECTION, EMP, SUM(ISNULL(WORKED, 0)) AS WORKED, SUM(ISNULL(EFF, 0)) AS EFF, SUM(ISNULL(AWOP, 0)) AS AWOP,
           SUM(SICK) AS SICK, SUM(OTHER) AS OTHER
    FROM #shf GROUP BY PERIOD, SECTION, EMP),
tot AS (SELECT PERIOD, PSEC, EMP, SUM(PAID) AS PAIDALL FROM pc GROUP BY PERIOD, PSEC, EMP)
SELECT pc.PERIOD, pc.CRSEC, pc.CREW, pc.EMP, pc.PAID, pc.REP,
       COALESCE(mt.WORKED, sec.WORKED * f.SHARE, 0) AS WORKED, COALESCE(mt.EFF, sec.EFF * f.SHARE, 0) AS EFF,
       COALESCE(mt.AWOP, sec.AWOP * f.SHARE, 0) AS AWOP, COALESCE(mt.SICK, sec.SICK * f.SHARE, 0) AS SICK,
       COALESCE(mt.OTHER, sec.OTHER * f.SHARE, 0) AS OTHER
INTO #clpc
FROM pc
LEFT JOIN mt ON mt.PERIOD = pc.PERIOD AND mt.CRSEC = pc.CRSEC AND mt.CREW = pc.CREW AND mt.EMP = pc.EMP
LEFT JOIN tot ON tot.PERIOD = pc.PERIOD AND tot.PSEC = pc.PSEC AND tot.EMP = pc.EMP
LEFT JOIN sec ON mt.EMP IS NULL AND sec.PERIOD = pc.PERIOD AND sec.SECTION = pc.PSEC AND sec.EMP = pc.EMP
CROSS APPLY (SELECT CASE WHEN tot.PAIDALL > 0 THEN pc.PAID / tot.PAIDALL ELSE 0 END AS SHARE) f;

-- 11. Bonus paid to the crews' people: #pay (step 3) for each person and crew gang, recoveries excluded.
--     SELECT ... FROM #pay p WHERE EXISTS (SELECT 1 FROM #clp c WHERE c.PERIOD = p.PERIOD AND c.GANG = p.RGANG AND c.EMP = p.EMP)
"""


def add_labour_sheet(wb, f, periods, run, number_formats=("#,##0.0", "#,##0.00")):
    d = queries.crew_labour(f)
    crews, rows = d["crews"], d["people"]
    n = len(periods) or 1
    S = lambda k: sum(r[k] for r in rows)  # noqa: E731
    reps = {(c["section"], c["crew"], e) for c in crews for e in c.get("rep_emps", [])}
    s = Sheet(wb, "Crew Labour")
    LINK = "GANGLINKEARN<month>: GANG, SECTION, GANGTYPE, CREW, GANGSHIFTS, MONTHSHIFTS"
    REG = "BONUSSHIFTS (attendance register): PERIOD, SECTION, GANG, EMPLOYEE_NO, SHIFTS_WORKED, EFF_SHIFTS, AWOP_SHIFTS, DAY0..DAYn"
    CALC = "PARTICIPANTSEARN<month>: SECTION, GANG, EMPLOYEE_NO, SHIFTSWORKED, SAFETYREP_IND"
    RULE = ("Each person is counted once per crew per month (#clpc, SQL Setup step 10): shifts worked / effective added over "
            "their gangs in the crew, AWOP / sick / other days once.")
    has_brk = "EXISTS (SELECT 1 FROM #crewgang b WHERE b.PERIOD = c.PERIOD AND b.SECTION = c.SECTION AND b.CREW = c.CREW AND b.GANGTYPE = 'BREAKNET')"
    sqls = [
        ("Avg labour breaking (per month, all crews)", sum(c["labour_breaking"] for c in crews) / n, LINK, "GANGSHIFTS, MONTHSHIFTS, GANGTYPE, CREW",
         "Average labour of the crews' breaking gangs (GANGSHIFTS: the gang's effective shifts in the bonus calculation ÷ MONTHSHIFTS, "
         f"the month's measuring shifts; policy 3 and 6.1.2.3), added over the crews and months, ÷ {n} months.",
         f"SELECT ROUND(SUM(LABOUR) / {n}, 4) AS value FROM #crewgang WHERE GANGTYPE = 'BREAKNET';", number_formats[0]),
        ("Avg labour cleaning (per month, all crews)", sum(c["labour_cleaning"] for c in crews) / n, LINK, "GANGSHIFTS, MONTHSHIFTS, GANGTYPE, CREW",
         f"Average labour of the crews' cleaning gangs (same section and CREW as a breaking gang), ÷ {n} months.",
         f"SELECT ROUND(SUM(LABOUR) / {n}, 4) AS value FROM #crewgang c WHERE GANGTYPE <> 'BREAKNET' AND {has_brk};", number_formats[0]),
        ("People (person-crew-months)", S("employees"), CALC, "EMPLOYEE_NO, GANG",
         "People in the bonus calculation for the crews' gangs, once per crew per month. " + RULE,
         "SELECT COUNT(*) AS value FROM #clpc;", "#,##0"),
        ("Safety reps (different people per crew)", len(reps), CALC, "SAFETYREP_IND",
         "Safety representatives (SAFETYREP_IND not 0), each person counted once per crew over the chosen months; added over the crews.",
         "SELECT COUNT(*) AS value FROM (SELECT DISTINCT CRSEC, CREW, EMP FROM #clpc WHERE REP = 1) x;", "#,##0"),
        ("Total shifts worked", S("worked"), REG, "SHIFTS_WORKED", "Shifts worked from the attendance register. " + RULE,
         "SELECT ROUND(SUM(WORKED), 2) AS value FROM #clpc;", number_formats[0]),
        ("Eff shifts", S("eff"), REG, "EFF_SHIFTS", "Efficiency shifts from the attendance register. " + RULE,
         "SELECT ROUND(SUM(EFF), 2) AS value FROM #clpc;", number_formats[0]),
        ("Paid shifts", S("paid_shifts"), CALC, "SHIFTSWORKED",
         "Shifts the bonus was paid on (SHIFTSWORKED, the same on each of a person's gang rows, so taken once per crew).",
         "SELECT ROUND(SUM(PAID), 2) AS value FROM #clpc;", number_formats[0]),
        ("Shifts lost due to AWOP", S("awop_shifts"), REG, "AWOP_SHIFTS", "AWOP shifts from the attendance register. " + RULE,
         "SELECT ROUND(SUM(AWOP), 2) AS value FROM #clpc;", number_formats[0]),
        ("Shifts lost due to sick leave", S("sick"), REG, "DAY0..DAYn",
         "Days coded as sick leave in the attendance register (codes in SQL Setup step 9). " + RULE,
         "SELECT ROUND(SUM(SICK), 2) AS value FROM #clpc;", number_formats[0]),
        ("Other shifts lost", S("other"), REG, "DAY0..DAYn",
         "Days not worked that are not AWOP, sick leave or a rostered day off: leave, training, suspension and other codes. " + RULE,
         "SELECT ROUND(SUM(OTHER), 2) AS value FROM #clpc;", number_formats[0]),
    ]
    cols = {}
    for what, value, tables, columns, expl, sql, fmt in sqls:
        cols[what] = s.add(what, value, tables, columns, expl, sql, run(sql), fmt)
    w, a, sk, o = (cols[k] for k in ("Total shifts worked", "Shifts lost due to AWOP", "Shifts lost due to sick leave", "Other shifts lost"))
    s.add("Attendance %", f"={w}2/({w}2+{a}2+{sk}2+{o}2)", "From the columns in this sheet", "—",
          "Shifts worked ÷ (worked + AWOP + sick + other lost). Rostered days off are not counted.",
          number_format="0.0%", formula_note="Formula: worked / (worked + AWOP + sick + other)")
    pay_where = ("FROM #pay p WHERE KIND <> 'recovery' "
                 "AND EXISTS (SELECT 1 FROM #clp c WHERE c.PERIOD = p.PERIOD AND c.GANG = p.RGANG AND c.EMP = p.EMP)")
    PAY = "PAYROLL (#pay, SQL Setup step 3) joined to #clp"
    cp = s.add("Production bonus paid (KA + 52 + HM) to the crews' people", S("production"), PAY, "EARNINGSVALUE, EARNINGSCODE, GANG, EMPLOYEE_NO",
               "What payroll paid each person for each of the crews' gangs as production bonus (codes KA + 52 + HM), recoveries excluded.",
               f"SELECT ROUND(SUM(VALUE), 2) AS value {pay_where} AND COMPONENT = 'production';",
               run(f"SELECT ROUND(SUM(VALUE), 2) AS value {pay_where} AND COMPONENT = 'production';"))
    cs_ = s.add("Safety bonus paid (71) to the crews' people", S("safety"), PAY, "EARNINGSVALUE, EARNINGSCODE, GANG, EMPLOYEE_NO",
                "What payroll paid the same people as safety bonus (code 71).",
                f"SELECT ROUND(SUM(VALUE), 2) AS value {pay_where} AND COMPONENT = 'safety';",
                run(f"SELECT ROUND(SUM(VALUE), 2) AS value {pay_where} AND COMPONENT = 'safety';"))
    s.add("Total bonus paid to the crews' people", f"={cp}2+{cs_}2", PAY, "—", "Production + safety.",
          formula_note="Formula: production + safety")
    s.add("Bonus lost due to sick leave (estimate)", -S("sick_rand"), "Program calculation", "—",
          "Per person: (bonus paid ÷ paid shifts) × shifts lost to sick leave, added up, shown as a negative. An estimate, so there is no "
          "check SQL: the bonus is paid pro-rata on shifts, so a shift not worked earns nothing.")
    _style(s.ws, s.col)
