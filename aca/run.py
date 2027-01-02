"""Build the ACA marketplace facility databases, one per state plus one of all of them.

    python -m aca.run AZ 2027               # download, build and report
    python -m aca.run TX FL 2027            # several states, each insurer file is read once
    python -m aca.run ALL 2027              # every state we have a source for
    python -m aca.run AZ 2027 --step hospitals # reread the hospitals' own price files
    python -m aca.run ALL 2027 --step build # rebuild from files already downloaded
"""

from __future__ import annotations

import argparse
import shutil
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

import duckdb

from . import download, hospital_files, price_files, state_exchanges

HERE = Path(__file__).parent
DATA = HERE.parent / "database" / "aca"

# The states whose 2027 marketplace runs on HealthCare.gov.
HEALTHCARE_GOV = (
    "AK AL AR AZ DE FL HI IA IN KS LA MI MO MS MT NC ND NE NH OH OK SC SD TN TX UT WI WV WY"
).split()
STATES = sorted(HEALTHCARE_GOV + state_exchanges.STATES)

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
    if not (raw / "hospital_plans.csv").exists():  # most states have not been checked yet
        download.write_csv(raw / "hospital_plans.csv", [], hospital_files.COLUMNS)
    con = duckdb.connect(str(draft))
    try:
        con.execute("SET threads = 2")  # three states build at once, so leave the computer usable
        con.execute("SET VARIABLE raw = ?", [raw.as_posix()])
        con.execute("SET VARIABLE state = ?", [state])
        con.execute("SET VARIABLE plan_year = ?", [year])
        con.execute(
            "SET VARIABLE plan_list_year = ?", [state_exchanges.plan_list_year(state, year)]
        )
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


def build_state(state: str, year: int) -> str:
    """Build one state. Returns what went wrong, or nothing."""
    raw = DATA / f"{state}_{year}"
    try:
        as_of = date.fromisoformat((raw / "downloaded_on.txt").read_text(encoding="utf-8").strip())
        build(raw, database_path(state, year), state, year, as_of)
    except (OSError, RuntimeError, duckdb.Error) as exc:
        return f"{state}: {exc}"
    return ""


def combine(databases: dict[str, Path], target: Path) -> None:
    """Put every state's tables in one database, with a state column."""
    draft = target.with_suffix(".draft")
    draft.unlink(missing_ok=True)
    con = duckdb.connect(str(draft))
    for number, (state, path) in enumerate(databases.items()):
        con.execute(f"ATTACH '{path.as_posix()}' AS one_state (READ_ONLY)")
        for table in (
            "facilities",
            "facility_plans",
            "plans",
            "issuers",
            "hospital_plans",
            "quality_log",
        ):
            columns = "*" if table == "facilities" else f"'{state}' AS state, *"
            start = f"CREATE TABLE {table} AS" if number == 0 else f"INSERT INTO {table}"
            con.execute(f"{start} SELECT {columns} FROM one_state.{table}")
        con.execute("DETACH one_state")
    repeated = con.execute(MUST_BE_EMPTY["a facility appears twice"]).fetchone()
    con.close()
    if repeated:
        raise RuntimeError("Combining stopped: a facility appears twice")
    draft.replace(target)


def report(database: Path) -> None:
    con = duckdb.connect(str(database), read_only=True)
    for title, sql in {
        "Insurers": "SELECT * EXCLUDE (index_url) FROM issuers ORDER BY status, plans DESC",
        "Facilities by rating": "SELECT rating, rating_reason, count(*) AS facilities FROM facilities GROUP BY ALL ORDER BY 1, 3 DESC",
        "Evidence for the ACA plans": "SELECT aca_evidence, count(*) AS facilities FROM facilities GROUP BY 1 ORDER BY 2 DESC",
        "Facilities by category": """
            SELECT category, count(*) AS facilities, count(*) FILTER (rating = 'High') AS high,
                count(*) FILTER (rating = 'Medium') AS medium, count(*) FILTER (rating = 'Low') AS low
            FROM facilities GROUP BY 1 ORDER BY 2 DESC""",
        "Quality log": "SELECT step, detail, sum(row_count)::BIGINT AS row_count FROM quality_log GROUP BY ALL ORDER BY 1, 3 DESC",
    }.items():
        print(f"\n{title}")
        con.sql(sql).show(max_rows=200, max_width=160)
    con.close()


def download_checks(folders: dict[str, Path], year: int) -> None:
    """Everything but the insurer directories: official lists, price files, NPI registry."""
    with download.new_client() as client:
        print("Official facility lists", flush=True)
        download.download_official_lists(client, folders)
        print("Price files", flush=True)
        years = {s: {year, state_exchanges.plan_list_year(s, year)} for s in folders}
        price_files.download_price_files(client, folders, years, DATA / "shared")
        print("NPI registry", flush=True)
        archive = download.download_registry(client, DATA / "shared", date.today())
        download.extract_registry(archive, folders)


def download_states(states: list[str], year: int) -> None:
    folders = {state: DATA / f"{state}_{year}" for state in states}
    progress = DATA / f"progress_{year}"
    for raw in folders.values():
        if (raw / "downloaded_on.txt").exists():  # finished before, so start fresh
            (raw / "downloaded_on.txt").unlink()
            shutil.rmtree(raw / "facilities", ignore_errors=True)
    with download.new_client() as client:
        print("Plans and insurers", flush=True)
        download.download_plans(client, folders, year, DATA / "shared")
        print("Insurer files", flush=True)
        download.download_facilities(client, folders, progress)
    download_checks(folders, year)
    for raw in folders.values():
        (raw / "downloaded_on.txt").write_text(date.today().isoformat(), encoding="utf-8")
    shutil.rmtree(progress)


def database_path(state: str, year: int) -> Path:
    return DATA / f"aca_{state.lower()}_{year}.duckdb"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])  # type: ignore[union-attr]
    parser.add_argument("states", nargs="+", type=str.upper, help="like AZ, or ALL")
    parser.add_argument("year", type=int)
    parser.add_argument(
        "--step",
        choices=["all", "download", "checks", "hospitals", "build", "report"],
        default="all",
    )
    args = parser.parse_args()

    states = STATES if args.states == ["ALL"] else args.states
    everything = DATA / f"aca_all_{args.year}.duckdb"

    if args.step in ("all", "download"):
        download_states(states, args.year)
    if args.step == "checks":
        download_checks({s: DATA / f"{s}_{args.year}" for s in states}, args.year)
    if args.step in ("all", "download", "hospitals"):
        print("Hospital price files", flush=True)
        hospital_files.download_hospital_files({s: DATA / f"{s}_{args.year}" for s in states})
    if args.step in ("all", "build"):
        with ProcessPoolExecutor(min(3, len(states))) as processes:
            problems = [
                p for p in processes.map(build_state, states, [args.year] * len(states)) if p
            ]
        built = {s: database_path(s, args.year) for s in STATES}
        combine({s: path for s, path in built.items() if path.exists()}, everything)
        if problems:
            raise SystemExit("\n".join(problems))
    if args.step in ("all", "build", "report"):
        report(database_path(states[0], args.year) if len(states) == 1 else everything)


if __name__ == "__main__":
    main()
