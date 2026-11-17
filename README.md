# Mining_incentive_system_Moab — Moab Khotsong Stoping Bonus Dashboard (MIS)

Flask management-information dashboard for the Moab Khotsong Stope Team Bonus (policy `MA_202507_STPTEAM_REV 04`,
see [docs/policy_REV04.md](docs/policy_REV04.md)). Built from the Doornkop MIS: same frontend, tabs and API contract;
only the data layer, labels and policy wording are Moab-specific.

**iCalc calculates. The MIS retrieves, analyses, interprets and presents.** Nothing here recalculates a bonus, executes an
iCalc formula or writes to the database. MinersEarn is excluded.

## Setup

```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

Database settings are in `config/config.yaml` (`localhost\MSSQLSERVER01`, `STPTM15000`, Windows authentication); any value can be
overridden in a `.env` file in the project root (gitignored, see `.env.example`), e.g. `DB_SERVER=...`, `DB_DATABASE=...`, `DB_USERNAME`, `DB_PASSWORD`, `DB_TRUSTED`.
Same variable names as Pakisa and Tshepong. To run on a server as a Windows service see [DEPLOY.md](DEPLOY.md).

## Run

```
.venv\Scripts\python run_web.py
```

Then open http://127.0.0.1:5004 (or press F5 in VS Code). `/api/health` reports the database connection.

All periods (202010 onwards) are loaded once and cached in `data/cache/` (gitignored); filters then work in memory, so changing the
period range does not re-run SQL. A period is reloaded automatically when its payroll or snapshot tables change, or when
`web/queries.py` changes. "Reload data" clears the cache.

## Verification

Data rules: [docs/data_model.md](docs/data_model.md); decrypted iCalc formulas (reference only): [docs/formulas_reference.md](docs/formulas_reference.md).

```
.venv\Scripts\python scripts\verify_dashboard.py           # app totals vs raw SQL, to the cent, every month
.venv\Scripts\python scripts\verify_components.py          # KA / 52 / HM / 71 = sum of their parts, every record
.venv\Scripts\python scripts\verify_payroll_vs_calc.py     # payroll vs the iCalc calculation per employee
.venv\Scripts\python scripts\verify_policy_vs_system.py    # REV04 vs the system's RATES and the data checks
.venv\Scripts\python scripts\explore_schema.py             # schema overview
```

## Layout

- `config/` — `config.yaml` defaults + `settings.py` (.env overrides)
- `web/app.py` — Flask routes; `web/queries.py` — all SQL; `web/audit.py` — Audit Pack; `web/templates/index.html` — the page
- `scripts/` — verification scripts; `docs/` — data model, policy, formula reference

## Differences from the Doornkop MIS (agreed 2026-11-17)

- Production = codes KA + 52 + HM, safety = 71; components breaking, sweepings, face advance, top-up, AWOP, penalty form, safety, safety rep.
- Gang types BREAKNET, CLEANNET, BACKFILL, EQUIPPING (section-linked in-direct gangs shown as EQUIPPING).
- Actual m² = WPTOTALM2; WPTOTALM2ADJ shown as adjusted m².
- No planned m² in the bonus system: the "Actual vs Planned m²" sub-tab and the planned / achievement columns are left out; the Forecast
  tab uses a typed m² target; crews are ranked by m² or m²/man.
- "Bonus Policy Simulator": edit the REV04 rate tables, safety %, sweepings, AWOP, designation factors and in-direct shares and see the effect on what payroll paid (an estimate: each person's real calculation parts are scaled by the change in the rate they were paid at; unchanged = payroll to the cent). The difficult-mining factors are shown for reference only. Sub-tab 2 lists where the system differs from REV04.
- Forecast sub-tabs 1–4 work (the Doornkop page calls `loadFct()` but its code is missing there; it was taken from the Mponeng page).
