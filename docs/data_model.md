# Moab Khotsong data model (STPTM15000) — verified findings

Database `STPTM15000` on `ICALC2000\DEVELOPMENT`, business unit `MA`, policy `MA_202507_STPTEAM_REV 04`
(see [policy_REV04.md](policy_REV04.md)). Dashboard periods **202010–202610** (73 months): 202010 is the first month
with every component column (face advance, top-up, SHIFTSWORKED). The iCalc Bonus Incentive System calculates;
this program only reads. Re-run the scripts in `scripts/` after any data refresh.

## Sources

| What | Source | Notes |
|---|---|---|
| **Real payroll (canonical)** | `PAYROLL` where `TABLENAME = 'PARTICIPANTSEARN'` | One row per payment send. Every rand figure comes from here. |
| Calc engine | `PARTICIPANTSEARN<P>` | Equal to payroll per employee to the cent in most months (scripts/verify_payroll_vs_calc.py). |
| Survey production | `PRODUCTIONEARN<P>` | One row per section + workplace (a survey import is sometimes loaded twice: identical rows → MAX). |
| Gang ↔ workplace ↔ crew | `GANGLINKEARN<P>` | Gang type, `CREW`, gang/crew m², efficiency, all gang-level bonus parts and indicators. |
| Section-linked gangs | `SECTIONLINKINGEARN<P>` | In-direct participants paid on the section averages (type EQUIPPING). |
| Settings | `RATES`, `FACTORS`, `CALENDAR` | Read only, for the "Policy vs System" tab. |
| Attendance | `BONUSSHIFTS` | Daily ADTeam codes (policy page 20), same layout as Doornkop. |
| **Excluded** | `MINERSEARN<P>`, payroll `TABLENAME = 'MINERSEARN'` | MinersEarn (stope miners: DR, 52, 71B) is excluded from every total; its payroll sum is shown as a note only. |

## PAYROLL codes (stope team, TABLENAME = PARTICIPANTSEARN)

| Code | Meaning | Calc column | Dashboard |
|---|---|---|---|
| `KA` | Stope team bonus = breaking + sweepings + AWOP penalty + penalty form | `EMPLOYEESTOPETEAMBONUS` | Production |
| `52` | Crew face advance bonus | `EMPLOYEEFINALFACEADBONUS` | Production |
| `HM` | Top-up bonus | `EMPLOYEEFINALTOPUPBONUS` | Production |
| `71` | Safety bonus (incl. safety representative bonus) | `EMPLOYEEFINALSAFETYBONUS` | Safety |

Earned bonus = gross (+) + same-month corrections (−); `GANG LIKE 'RECOVERY%'` = recoveries of earlier overpayments, shown apart.
`Dummy` corrections and recoveries take the gang of the employee's gross send (same rules as Doornkop / Mponeng).
Payroll books a person's whole bonus under one gang, while the calculation can split it over several gangs — compare per employee.

## Gang types (config.yaml scope)

| Type | Source | Meaning |
|---|---|---|
| `BREAKNET` | GANGLINKEARN | Breaking gang (direct) — the "breaking gang" of every crew page |
| `CLEANNET` | GANGLINKEARN | Cleaning gang (direct) |
| `BACKFILL` | GANGLINKEARN | Backfill / centre gully crew (paid like direct crews, shifts not in the efficiency) |
| `EQUIPPING` | GANGLINKEARN and SECTIONLINKINGEARN | In-direct participants. PARTICIPANTSEARN gives section-linked gangs the default type `ANCILLARY`; shown as EQUIPPING (user decision 2026-11-17). |

Gang type priority: month's GANGLINKEARN → SECTIONLINKINGEARN → PARTICIPANTSEARN → nearest month. 202010–202610: 0 rand unmapped.
A crew (`CREW`) = its BREAKNET + CLEANNET (+ BACKFILL) gangs, all with the same crew m². Crew names are compared case-insensitively,
as SQL Server / iCalc do ('…MShift' = '…Mshift'); the breaking gang's spelling is shown. `CREWS` disagrees with `GANGLINKEARN.CREW` for some
gangs, so the calc's own `GANGLINKEARN.CREW` is used.

## m²

- **Actual m² = `WPTOTALM2`** = stope m² + ledge m² (+ non-production units − offline m²), per section + workplace (MAX).
- Adjusted m² = `WPTOTALM2ADJ` = WPTOTALM2 × `WPADJUSTMENTRATE` (wide raise ×3, pillar ×1.5, winze ×1.3/×1.5, shaft pillar ×1.3/×2,
  re-establishment ×3, below level ×3) — what the bonus is calculated on; shown in notes, the Audit Pack and workplace detail.
- Gang m² = `GANGTOTALSQM` (survey m² of the gang's workplaces), once per gang.
- **No planned / target m²** exists in the bonus system — the planned-m² pages are left out (user decision); the Forecast tab takes a typed target.

## Calc engine identities (every record, 73/73 months — `scripts/verify_components.py`)

- `KA = EMPLOYEEBREAKBONUS + EMPLOYEESWEEPINGBONUS + EMPLOYEEAWOPPENALTY + EMPLOYEEPENALTY`
- `52 = EMPLOYEEFACEADBONUS + EMPLOYEEFACEADAWOPPENALTY`; `HM = EMPLOYEETOPUPBONUS + EMPLOYEETOPUPAWOPPENALTY`
- `71 = EMPLOYEESAFETYBONUS + EMPLOYEESAFETYREPBONUS + EMPLOYEESAFETYAWOPPENALTY`
- Component split on the dashboard: breaking, sweepings, face advance, top-up, AWOP (production side), penalty form; safety, safety rep.
- How each value is derived: [formulas_reference.md](formulas_reference.md) (decrypted iCalc formulas, reference only).

## Verification (2026-11-17)

- `scripts/verify_dashboard.py`: dashboard = raw SQL per section and code, m² = raw SQL — **73/73 months to the cent**.
- `scripts/verify_components.py`: **73/73 months**, every record.
- Audit Pack: 75/75 values (Oct-25–Sep-26, all sections) and 43/43 (Jan–Jun-21, MAAC) match their SQL checks.
- Payroll vs calc: 0 differing employees in most months (e.g. 202609, 202510); small re-calculations after payment in a few months.

## Labour Analysis

As Doornkop, with: average labour = `GANGSHIFTS ÷ MONTHSHIFTS` (the gang's effective shifts in the calculation ÷ measuring shifts — the
denominator of the policy's m²/man); paid shifts = `SHIFTSWORKED`; safety rep = `SAFETYREP_IND`; incidents = `SAFETYIND` ≠ 0; the
"Physical Cond" column (no Moab data) shows Golden Control failures (`GCONTROLIND` G/GG, from 202507). Safety penalty = safety bonus below
the breaking bonus (full safety = 100% of breaking).

## Doornkop functionality not applicable at Moab

Stoping width, condition (physical condition score), trigger and safety trigger, driller bonus (BF), Section 54, mid-month / month-end
sweepings penalty, afternoon shift, store men, miners — replaced by Moab's own parts (face advance, top-up, sweepings bonus, area mined
factor, Golden Control). The Moab "Bonus Policy Simulator" edits the system's RATES tables and scales each person's calculation parts by the change in the rate they were paid at (band lookups per workplace, month by month); difficult-mining factors are not editable yet.
