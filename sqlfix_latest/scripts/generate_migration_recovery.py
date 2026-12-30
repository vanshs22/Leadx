"""Regenerate the per-migration entries of MIGRATION_RECOVERY.json from the canonical SQL.

For every migration that adds a constraint, a NOT NULL or a unique index, list each statement with a
count query that returns the rows which would make it fail. The queries are a procedure to run on a restored copy
before applying; `existing_data` stays "unreviewed" until an operator records a review in the signed release record.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RISKY = re.compile(
    r"alter\s+table\b[^;]*?\badd\s+constraint\b[^;]*;|alter\s+table\b[^;]*?\bset\s+not\s+null\b[^;]*;|create\s+unique\s+index\b[^;]*;",
    re.I,
)


def _balanced(text: str, start: int) -> str:
    depth = 0
    for i in range(start, len(text)):
        depth += text[i] == "("
        depth -= text[i] == ")"
        if depth == 0:
            return text[start + 1:i]
    return text[start + 1:]


def probe(stmt: str) -> str:
    flat = " ".join(stmt.split())
    m = re.match(r"(?i)create unique index (?:if not exists )?\S+ on (?:only )?(\S+?)\s*(?:using \w+\s*)?\((.*)", flat)
    if m:
        table, rest = m.group(1), "(" + m.group(2)
        cols = _balanced(rest, 0)
        where = re.search(r"(?i)\bwhere\b(.*?);?$", rest[len(cols) + 2:])
        pred = f" WHERE {where.group(1).strip().rstrip(';')}" if where else ""
        return f"SELECT {cols}, count(*) FROM {table}{pred} GROUP BY {cols} HAVING count(*) > 1;"
    m = re.match(r"(?i)alter table (?:if exists )?(?:only )?(\S+) alter column (\w+) set not null", flat)
    if m:
        return f"SELECT count(*) FROM {m.group(1)} WHERE {m.group(2)} IS NULL;"
    m = re.match(r"(?i)alter table (?:if exists )?(?:only )?(\S+) add constraint \S+ check\s*\(", flat)
    if m:
        expr = _balanced(flat, flat.index("(", flat.lower().index(" check")))
        return f"SELECT count(*) FROM {m.group(1)} WHERE NOT ({expr});"
    m = re.match(r"(?i)alter table (?:if exists )?(?:only )?(\S+) add constraint \S+ foreign key\s*\((.*?)\)\s*references\s+(\S+?)\s*\((.*?)\)", flat)
    if m:
        t, c, rt, rc = m.groups()
        return f"SELECT count(*) FROM {t} x WHERE x.{c} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {rt} y WHERE y.{rc} = x.{c});"
    return "Inspect manually: no automatic probe for this statement form."


def build() -> dict:
    out = {}
    for path in sorted((ROOT / "supabase" / "migrations").glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        stmts = [m.group(0) for m in RISKY.finditer(text) if "create table" not in m.group(0).lower()]
        if not stmts:
            continue
        probes = [{"statement": " ".join(s.split())[:200], "probe": probe(s)} for s in stmts]
        out[path.name] = {
            "existing_data": f"unreviewed: {len(stmts)} statement(s) can fail or invalidate rows already in a populated database; every probe below must return 0 rows or a 0 count",
            "validation": "restore the latest backup to a disposable schema, run each probe, fix offending rows, then apply the migration there first",
            "recovery": "forward-fix the offending rows and re-run; " + ("the part before COMMIT may already be applied, and running it again is safe" if re.search(r"(?m)^COMMIT;", text) else "the migration runs in one transaction so a failure leaves the schema unchanged"),
            "rollback": "restore the pre-apply backup (no automatic down migration)",
            "probes": probes,
        }
    return out


if __name__ == "__main__":
    path = ROOT / "MIGRATION_RECOVERY.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta["migrations"] = build()
    path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(meta['migrations'])} migration entries")
