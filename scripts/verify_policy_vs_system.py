"""The REV04 policy against the bonus system's own settings (RATES) and what was paid — the same checks as the
dashboard's "Bonus Policy vs System" tab, printed. Read only: nothing is recalculated.

Usage: .venv\\Scripts\\python scripts\\verify_policy_vs_system.py [start end]   (default: the last 12 periods)
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8")
from web import queries  # noqa: E402

ps = queries.periods()
start, end = (sys.argv[1], sys.argv[2]) if len(sys.argv) > 2 else (ps[-12], ps[-1])
d = queries.simulator_data(queries.Filters(start, end))
print(f"Settings: RATES of {d['settings_period']}; paid figures {d['periods'][0]}–{d['periods'][-1]}\n")
for s in d["settings"]:
    print(("DIFFERS " if s["differs"] else "ok      ") + f"{s['label']:<58} system: {s['system']}  |  REV04: {s['policy']}"
          + (f"  ({s['note']})" if s["note"] else ""))
print("\nData checks:")
print(json.dumps(d["discrepancies"], indent=1, default=str))
