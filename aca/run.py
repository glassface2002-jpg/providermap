"""Build the ACA marketplace facility database for one state.

    python -m aca.run AZ 2027              # download, build and report
    python -m aca.run AZ 2027 --step build # rebuild from files already downloaded
"""

from __future__ import annotations

import argparse
import shutil
from datetime import date
from pathlib import Path

import duckdb

from . import download

HERE = Path(__file__).parent
DATA = HERE.parent / "database" / "aca"

# Each of these must find nothing, or the build stops and the old database stays.
MUST_BE_EMPTY = {
    "a facility appears twice": "SELECT facility_id FROM facilities GROUP BY 1 HAVING count(*) > 1",
    "a listing points to a missing facility": "SELECT * FROM facility_plans ANTI JOIN facilities USING (facility_id)",
    "a listing points to a missing plan": "SELECT * FROM facility_plans ANTI JOIN plans USING (plan_id)",
    "a facility has no plan": "SELECT * FROM facilities ANTI JOIN facility_plans USING (facility_id)",
    "an NPI was never looked up": "SELECT npi FROM facilities ANTI JOIN nppes USING (npi)",
}


def build(raw: Path, database: Path, state: str, year: int, as_of: date) -> None:
    """Build into a temporary file, check it, then swap it in."""
    draft = database.with_suffix(".draft")
    draft.unlink(missing_ok=True)
    con = duckdb.connect(str(draft))
    try:
        con.execute("SET VARIABLE raw = ?", [raw.as_posix()])
        con.execute("SET VARIABLE state = ?", [state])
        con.execute("SET VARIABLE plan_year = ?", [year])
        con.execute("SET VARIABLE as_of = ?", [as_of])
        for script in ("build.sql", "checks.sql"):
            con.execute((HERE / script).read_text(encoding="utf-8"))
        problems = [name for name, sql in MUST_BE_EMPTY.items() if con.execute(sql).fetchone()]
        if not con.execute("SELECT * FROM facilities LIMIT 1").fetchone():
            problems.append("no facilities were loaded")
    finally:
        con.close()
    if problems:
        raise RuntimeError("Build stopped: " + "; ".join(problems))
    draft.replace(database)


def report(database: Path) -> None:
    con = duckdb.connect(str(database), read_only=True)
    for title, sql in {
        "Insurers": "SELECT * EXCLUDE (index_url) FROM issuers ORDER BY status, plans DESC",
        "Facilities by rating": "SELECT rating, rating_reason, count(*) AS facilities FROM facilities GROUP BY ALL ORDER BY 1, 3 DESC",
        "Facilities by category": """
            SELECT category, count(*) AS facilities, count(*) FILTER (rating = 'High') AS high,
                count(*) FILTER (rating = 'Medium') AS medium, count(*) FILTER (rating = 'Low') AS low
            FROM facilities GROUP BY 1 ORDER BY 2 DESC""",
        "Quality log": "SELECT step, detail, sum(row_count)::BIGINT AS row_count FROM quality_log GROUP BY ALL ORDER BY 1, 3 DESC",
    }.items():
        print(f"\n{title}")
        con.sql(sql).show(max_rows=50, max_width=160)
    con.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])  # type: ignore[union-attr]
    parser.add_argument("state", type=str.upper)
    parser.add_argument("year", type=int)
    parser.add_argument("--step", choices=["all", "download", "build", "report"], default="all")
    args = parser.parse_args()

    raw = DATA / f"{args.state}_{args.year}"
    database = DATA / f"aca_{args.state.lower()}_{args.year}.duckdb"
    stamp = raw / "downloaded_on.txt"

    if args.step in ("all", "download"):
        if stamp.exists():  # the last download finished, so start fresh instead of resuming
            stamp.unlink()
            shutil.rmtree(raw / "facilities", ignore_errors=True)
        with download.new_client() as client:
            print("Plans and insurers")
            download.download_plans(client, raw, args.state, args.year)
            print("Official facility lists")
            download.download_official_lists(client, raw, args.state)
            print("Insurer files")
            download.download_facilities(client, raw, args.state)
            print("NPI registry")
            archive = download.download_registry(client, DATA / "shared", date.today())
            download.extract_registry(archive, raw, args.state)
        stamp.write_text(date.today().isoformat(), encoding="utf-8")
    if args.step in ("all", "build"):
        as_of = date.fromisoformat(stamp.read_text(encoding="utf-8").strip())
        build(raw, database, args.state, args.year, as_of)
    if args.step in ("all", "build", "report"):
        report(database)


if __name__ == "__main__":
    main()
