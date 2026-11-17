"""Dump a schema overview of the configured database (independent of the web app's queries).

Usage:  .venv\\Scripts\\python scripts\\explore_schema.py [--columns]

Prints every table/view (per-period tables like FOO202604 collapsed to FOO<YYYYMM>) with
row counts, and with --columns the column list of each non-period object.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web.queries import rows  # noqa: E402

show_columns = "--columns" in sys.argv

objects = rows("""
    SELECT o.type, s.name AS sch, o.name,
           (SELECT SUM(p.rows) FROM sys.partitions p
             WHERE p.object_id = o.object_id AND p.index_id IN (0, 1)) AS n
    FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id
    WHERE o.type IN ('U', 'V')
    ORDER BY o.type, o.name
""")

groups = {}
for o in objects:
    m = re.match(r"^(.*?)(\d{6})$", o["name"])
    key = (o["type"].strip(), o["sch"], (m.group(1) + "<YYYYMM>") if m else o["name"])
    g = groups.setdefault(key, {"count": 0, "rows": 0, "periods": []})
    g["count"] += 1
    g["rows"] += o["n"] or 0
    if m:
        g["periods"].append(m.group(2))

for (typ, sch, name), g in sorted(groups.items()):
    span = f"  periods {min(g['periods'])}..{max(g['periods'])} ({g['count']})" if g["periods"] else ""
    print(f"{typ} {sch}.{name:<40} rows={g['rows']:>10}{span}")

if show_columns:
    for (typ, sch, name), g in sorted(groups.items()):
        if g["periods"]:
            continue
        cols = rows("""
            SELECT c.name, t.name AS type_name, c.max_length
            FROM sys.columns c JOIN sys.types t ON t.user_type_id = c.user_type_id
            WHERE c.object_id = OBJECT_ID(:obj) ORDER BY c.column_id
        """, obj=f"{sch}.{name}")
        print(f"\n[{typ}] {sch}.{name}")
        for c in cols:
            print(f"    {c['name']:<32} {c['type_name']}({c['max_length']})")
