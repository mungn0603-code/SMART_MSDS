"""CAS -> CAMEO 반응성 그룹 매핑 테이블 시드 스크립트.

사용법:
    python scripts/2_registry/build_chemical_group_membership.py --csv <mapping.csv> [--db <db_path>]
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "data" / "reactivity_reference.db"


def seed_memberships(csv_path: Path, db_path: Path) -> None:
    if not csv_path.exists():
        raise SystemExit(f"입력 CSV를 찾을 수 없습니다: {csv_path}")

    with closing(sqlite3.connect(db_path)) as conn:
        cur = conn.cursor()
        cur.executescript(
            """
CREATE TABLE IF NOT EXISTS chemicals (
    chemical_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    cas_number    TEXT NOT NULL UNIQUE,
    chemical_name TEXT,
    source        TEXT NOT NULL DEFAULT 'CAMEO_scrape'
);

CREATE TABLE IF NOT EXISTS chemical_group_membership (
    membership_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chemical_id   INTEGER NOT NULL REFERENCES chemicals(chemical_id),
    group_id      INTEGER NOT NULL REFERENCES reactivity_groups(group_id),
    source        TEXT NOT NULL DEFAULT 'CAMEO_scrape',
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(chemical_id, group_id)
);
"""
        )
        conn.commit()
        print("schema ready")

        n_chem, n_mem, skipped = 0, 0, 0
        with csv_path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                cas = row["CAS_Number"].strip()
                name = row["Chemical_Name"].strip()
                gids_raw = row["Reactive_Group_IDs"].strip()
                if not cas or not gids_raw:
                    skipped += 1
                    continue
                cur.execute(
                    "INSERT OR IGNORE INTO chemicals (cas_number, chemical_name) VALUES (?, ?)",
                    (cas, name),
                )
                cur.execute("SELECT chemical_id FROM chemicals WHERE cas_number = ?", (cas,))
                chem_id = cur.fetchone()[0]
                n_chem += 1
                for gid in gids_raw.split(";"):
                    gid = gid.strip()
                    if not gid.isdigit():
                        continue
                    cur.execute(
                        "INSERT OR IGNORE INTO chemical_group_membership (chemical_id, group_id) VALUES (?, ?)",
                        (chem_id, int(gid)),
                    )
                    n_mem += 1

        conn.commit()
        print(f"processed CAS rows: {n_chem}  membership rows inserted: {n_mem}  skipped(no CAS/group): {skipped}")

        cur.execute("SELECT COUNT(*) FROM chemicals")
        print("total chemicals:", cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM chemical_group_membership")
        print("total memberships:", cur.fetchone()[0])
        cur.execute("SELECT COUNT(DISTINCT group_id) FROM chemical_group_membership")
        print("groups covered:", cur.fetchone()[0], "/ 68")
        cur.execute(
            """
            SELECT rg.group_id, rg.group_name, COUNT(*)
            FROM chemical_group_membership m JOIN reactivity_groups rg ON rg.group_id=m.group_id
            GROUP BY rg.group_id ORDER BY COUNT(*) ASC LIMIT 5
            """
        )
        print("적은 그룹(하위5):", cur.fetchall())


def main() -> None:
    ap = argparse.ArgumentParser(description="CAS -> CAMEO 반응성 그룹 매핑 시드")
    ap.add_argument("--csv", type=Path, required=True, help="CAS_Number/Chemical_Name/Reactive_Group_IDs CSV 경로")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help="대상 SQLite DB 경로")
    args = ap.parse_args()
    seed_memberships(args.csv, args.db)


if __name__ == "__main__":
    main()
