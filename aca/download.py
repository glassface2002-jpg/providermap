"""Step 1: download everything the ACA database is built from.

Insurer files are huge (gigabytes), mostly about individual doctors, and often cover
many states. So each file is read once, as a stream, and only the facility records
are saved, in the folder of every state they belong to.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from typing import IO, Any

import httpx
import openpyxl

from . import state_exchanges

PUF_URL = "https://download.cms.gov/marketplace-puf/{year}/{name}.zip"
CMS_CATALOG_URL = "https://data.cms.gov/data.json"
CMS_DATASET_URL = (
    "https://data.cms.gov/provider-data/api/1/metastore/schemas/dataset/items/{dataset_id}"
)
REGISTRY_URL = "https://download.cms.gov/nppes/NPPES_Data_Dissemination_{month}_V2.zip"

# Medicare enrollment lists. These carry NPIs, so facilities can be matched exactly.
ENROLLMENT_LISTS = {
    "Hospital": "Hospital Enrollments",
    "Nursing facility": "Skilled Nursing Facility Enrollments",
    "Home health": "Home Health Agency Enrollments",
    "Hospice": "Hospice Enrollments",
    "Health center": "Federally Qualified Health Center Enrollments",
    "Rural health clinic": "Rural Health Clinic Enrollments",
}
# The enrollment lists mostly leave out the phone. These Medicare lists have it, under the same CCN.
PHONE_LISTS = {
    "Hospital": ("xubh-q36u", "Facility ID"),
    "Nursing facility": ("4pq5-n9py", "CMS Certification Number (CCN)"),
    "Home health": ("6jpm-sxkc", "CMS Certification Number (CCN)"),
    "Hospice": ("yc9t-dgbk", "CMS Certification Number (CCN)"),
}
SURGERY_CENTERS_ID = "4jcv-atw7"
DIALYSIS_ID = "23ew-n7w9"
SUPPLIERS_ID = "ct36-nrcq"
LABS_TITLE = "Provider of Services File - Clinical Laboratories"
HEALTH_CENTERS_URL = (
    "https://data.hrsa.gov/DataDownload/DD_Files/"
    "Health_Center_Service_Delivery_and_LookAlike_Sites.csv"
)

# Files the insurer itself names as holding only individual people.
PEOPLE_ONLY_FILE = re.compile(r"provider_individual_", re.I)

# Some insurers publish one file per state. If this many records in a row all belong to a
# single other state, the rest of that file is not downloaded.
ONE_STATE_SAMPLE = 1000

WHITESPACE_AND_COMMAS = re.compile(r"[\s,]*")
MAX_RECORD_CHARS = 60_000_000


def new_client() -> httpx.Client:
    return httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(60, connect=15),
        headers={"User-Agent": "facility-directory-client/1.0"},
    )


# ---------------------------------------------------------------- small helpers


def write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def iter_records(chunks: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Yield each object of a huge JSON array without loading the whole file.

    Raises ``ValueError`` if the file is cut short or is not a JSON array, so a
    half-downloaded file can never pass for a complete one.
    """
    decoder = json.JSONDecoder()
    buffer = ""
    started = finished = False
    for chunk in chunks:
        buffer += chunk
        if not started:
            buffer = buffer.lstrip("\ufeff \t\r\n")
            if not buffer:
                continue
            if buffer[0] != "[":
                raise ValueError("not a JSON array")
            buffer, started = buffer[1:], True
        position = 0
        while not finished:
            position = WHITESPACE_AND_COMMAS.match(buffer, position).end()  # type: ignore[union-attr]
            if position >= len(buffer):
                break
            if buffer[position] == "]":
                finished = True
                break
            try:
                record, position = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                break  # the rest of this record is in the next chunk
            if isinstance(record, dict):
                yield record
        buffer = buffer[position:]
        if len(buffer) > MAX_RECORD_CHARS:
            raise ValueError("unreadable JSON")
    if not finished:
        raise ValueError("file ended early")


def facility_for_state(record: dict[str, Any], issuer: str, state: str) -> dict[str, Any] | None:
    """Keep a record only if it is a facility listed under this insurer's plans here."""
    if str(record.get("type", "")).upper() != "FACILITY":
        return None
    prefix = f"{issuer}{state}"
    plans = [p for p in record.get("plans") or [] if str(p.get("plan_id", "")).startswith(prefix)]
    if not plans:
        return None
    return {
        "issuer_id": issuer,
        "npi": str(record.get("npi") or "").strip(),
        "facility_name": record.get("facility_name"),
        "facility_types": record.get("facility_type") or [],
        "last_updated_on": record.get("last_updated_on"),
        "addresses": [
            {k: a.get(k) for k in ("address", "address_2", "city", "state", "zip", "phone")}
            for a in record.get("addresses") or []
        ],
        "plans": [
            {
                "plan_id": str(p["plan_id"])[:14],
                "tier": p.get("network_tier"),
                "years": [int(y) for y in p.get("years") or []],
            }
            for p in plans
        ],
    }


# ---------------------------------------------------------------- plans and insurers


def federal_plans(client: httpx.Client, year: int) -> tuple[list[dict[str, str]], dict[str, str]]:
    """CMS's own list of HealthCare.gov plans and of each insurer's directory link."""
    body = client.get(PUF_URL.format(year=year, name="plan-attributes-puf")).raise_for_status()
    with zipfile.ZipFile(io.BytesIO(body.content)) as archive:
        name = next(n for n in archive.namelist() if n.lower().endswith(".csv"))
        rows = state_exchanges.read_csv(archive.read(name))

    body = client.get(PUF_URL.format(year=year, name="machine-readable-url-puf")).raise_for_status()
    with zipfile.ZipFile(io.BytesIO(body.content)) as archive:
        name = next(n for n in archive.namelist() if n.lower().endswith(".xlsx"))
        book = openpyxl.load_workbook(io.BytesIO(archive.read(name)), read_only=True)
    links = {}  # an insurer ID belongs to one state, so the ID alone is enough
    for sheet in book.worksheets:
        for cells in sheet.iter_rows(values_only=True):
            values = [str(v).strip() for v in cells if v is not None]
            url = next((v for v in values if v.lower().startswith("http")), None)
            issuer = next((v for v in values if re.fullmatch(r"\d{5}", v)), None)
            if url and issuer:
                links[issuer] = url
    return rows, links


def download_plans(client: httpx.Client, folders: dict[str, Path], year: int, shared: Path) -> None:
    """The medical plans on each state's marketplace, and each insurer's directory link."""
    rows: list[dict[str, str]] = []
    links = {i["issuer_id"]: i["index_url"] for i in state_exchanges.insurers()}
    if not folders.keys() <= set(state_exchanges.STATES):
        found, found_links = federal_plans(client, year)
        rows += found
        links |= found_links
    if "GA" in folders:
        found, found_links = state_exchanges.georgia(client, year)
        rows += found
        links |= found_links
    for state in folders.keys() & state_exchanges.PUF_NAMES.keys():
        list_year = state_exchanges.plan_list_year(state, year)
        rows += state_exchanges.cms_state_plans(client, state, list_year, shared / "plan_lists")

    plans: dict[str, dict[str, dict[str, str]]] = {}
    for row in rows:
        if (
            row["MarketCoverage"] == "Individual"
            and row["DentalOnlyPlan"] == "No"
            and row["QHPNonQHPTypeId"] in ("Both", "On the Exchange")
        ):
            plans.setdefault(row["StateCode"], {})[row["StandardComponentId"]] = {
                "plan_id": row["StandardComponentId"],
                "issuer_id": row["IssuerId"],
                "issuer_name": row["IssuerMarketPlaceMarketingName"],
                "plan_name": row["PlanMarketingName"],
                "plan_type": row["PlanType"],
                "metal_level": row["MetalLevel"],
                "network_id": row["NetworkId"],
            }

    for state, raw in folders.items():
        if state not in plans:
            raise RuntimeError(f"There are no {year} medical plans for {state}")
        listed = list(plans[state].values())
        write_csv(raw / "plans.csv", listed, list(listed[0]))
        issuers = {p["issuer_id"]: p["issuer_name"] for p in listed}
        write_csv(
            raw / "issuers.csv",
            [
                {"issuer_id": i, "issuer_name": n, "index_url": links.get(i)}
                for i, n in issuers.items()
            ],
            ["issuer_id", "issuer_name", "index_url"],
        )


def download_provider_file(
    client: httpx.Client, url: str, log_path: Path, targets: dict[str, Path]
) -> dict[str, Any]:
    """Stream one insurer file and save its facilities. Finished files are not re-read.

    ``targets`` says where each insurer's facilities go. Its keys look like "13877AZ".
    """
    wanted = sorted(targets)
    if log_path.exists():
        saved: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
        if (saved["url"], saved["wanted"]) == (url, wanted) and saved["status"].startswith(
            ("ok", "skipped")
        ):
            return saved
    wanted_states = {key[5:] for key in wanted}
    result: dict[str, Any] = {"url": url, "wanted": wanted}
    for _attempt in range(3):
        result.update(status="ok", records=0, kept=dict.fromkeys(wanted, 0))
        for target in targets.values():
            target.unlink(missing_ok=True)
        files: dict[str, IO[str]] = {}
        try:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                states: set[str] = set()
                for record in iter_records(response.iter_text(chunk_size=1_000_000)):
                    result["records"] += 1
                    listed = {str(p.get("plan_id", ""))[:7] for p in record.get("plans") or []}
                    for key in listed & targets.keys():
                        kept = facility_for_state(record, key[:5], key[5:])
                        if kept:
                            if key not in files:
                                targets[key].parent.mkdir(parents=True, exist_ok=True)
                                files[key] = targets[key].open("w", encoding="utf-8")
                            files[key].write(json.dumps(kept) + "\n")
                            result["kept"][key] += 1
                    if result["records"] <= ONE_STATE_SAMPLE:
                        states |= {key[5:] for key in listed}
                    elif len(states) == 1 and not states & wanted_states:
                        result["status"] = f"skipped, only lists {states.pop()}"
                        break
            break
        except httpx.HTTPStatusError as exc:
            result["status"] = f"http {exc.response.status_code}"
            break  # the insurer said no, so do not push
        except (httpx.HTTPError, ValueError) as exc:
            result["status"] = f"{type(exc).__name__}: {exc}"[:120]
        finally:
            for file in files.values():
                file.close()
    if not result["status"].startswith(("ok", "skipped")):
        for target in targets.values():
            target.unlink(missing_ok=True)  # never keep half a file
        result["kept"] = dict.fromkeys(wanted, 0)
    log_path.write_text(json.dumps(result), encoding="utf-8")
    return result


def download_job(job: tuple[str, Path, dict[str, Path]]) -> dict[str, Any]:
    with new_client() as client:
        return download_provider_file(client, *job)


def read_index(client: httpx.Client, index_url: str) -> tuple[list[str], str]:
    """The provider files an insurer's index page points to, or what went wrong."""
    try:
        if not index_url:
            return [], "no directory link found"
        response = client.get(index_url).raise_for_status()
        urls = json.loads(response.content.decode("utf-8-sig"))["provider_urls"]
        return list(dict.fromkeys(u.strip() for u in urls)), "ok"
    except httpx.HTTPStatusError as exc:
        return [], f"http {exc.response.status_code}"
    except json.JSONDecodeError:
        return [], "sent a web page instead of data"
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        return [], f"{type(exc).__name__}: {exc}"[:120]


def take_turns(jobs: list[Any], owners: list[str]) -> list[Any]:
    """Reorder jobs so the insurers alternate and no website gets all the requests at once."""
    seen: dict[str, int] = {}
    turns = []
    for number, owner in enumerate(owners):
        seen[owner] = seen.get(owner, 0) + 1
        turns.append((seen[owner], number))
    return [jobs[number] for _, number in sorted(turns)]


def download_facilities(
    client: httpx.Client, folders: dict[str, Path], progress: Path, workers: int = 5
) -> None:
    """Read every insurer file once. ``progress`` holds one small log per finished file."""
    progress.mkdir(parents=True, exist_ok=True)
    indexes: dict[str, list[str]] = {}
    for state, raw in folders.items():
        with (raw / "issuers.csv").open(encoding="utf-8") as fh:
            for issuer in csv.DictReader(fh):
                indexes.setdefault(issuer["index_url"], []).append(issuer["issuer_id"] + state)

    log: dict[str, list[dict[str, Any]]] = {state: [] for state in folders}

    def note(keys: list[str], url: str, status: str, **counts: int) -> None:
        for key in keys:
            log[key[5:]].append({"issuer_id": key[:5], "url": url, "status": status, **counts})

    names: dict[str, str] = {}
    wanted: dict[str, list[str]] = {}
    owners: dict[str, str] = {}
    with ThreadPoolExecutor(workers) as pool:
        answers = list(pool.map(lambda url: read_index(client, url), indexes))
    for (index_url, keys), (urls, problem) in zip(indexes.items(), answers, strict=True):
        if problem != "ok":
            note(keys, index_url, problem)
        prefix = hashlib.md5(index_url.encode()).hexdigest()[:8]
        for number, url in enumerate(urls):
            if PEOPLE_ONLY_FILE.search(url):
                note(keys, url, "skipped, people only")
                continue
            names.setdefault(url, f"{prefix}_{number:04}")
            owners.setdefault(url, index_url)
            wanted.setdefault(url, []).extend(keys)

    jobs = [
        (
            url,
            progress / f"{names[url]}.json",
            {
                key: folders[key[5:]] / "facilities" / key[:5] / f"{names[url]}.jsonl"
                for key in keys
            },
        )
        for url, keys in wanted.items()
    ]
    jobs = take_turns(jobs, list(owners.values()))
    with ProcessPoolExecutor(workers) as processes:
        waiting = [processes.submit(download_job, job) for job in jobs]
        for done, future in enumerate(as_completed(waiting), 1):
            result = future.result()
            for key in result["wanted"]:
                note(
                    [key],
                    result["url"],
                    result["status"],
                    records=result["records"],
                    kept=result["kept"][key],
                )
            print(
                f"  {done}/{len(jobs)} {result['url'][8:60]} {result['status']}: "
                f"kept {sum(result['kept'].values())}",
                flush=True,
            )
    for state, raw in folders.items():
        rows = sorted(log[state], key=lambda row: (row["issuer_id"], row["url"] or ""))
        write_csv(raw / "source_files.csv", rows, ["issuer_id", "url", "status", "records", "kept"])


# ---------------------------------------------------------------- official lists


def latest_enrollment_url(catalog: list[dict[str, Any]], title: str) -> str:
    """CMS lists every release separately, titled like "Hospital Enrollments : 2026-11-01"."""
    releases = [
        (d["title"], file["downloadURL"])
        for d in catalog
        if d["title"].split(" : ")[0].strip() == title
        for file in d["distribution"]
        if file.get("downloadURL", "").endswith(".csv")
    ]
    return str(max(releases)[1])


def read_csv_url(client: httpx.Client, url: str) -> list[dict[str, str]]:
    body = client.get(url).raise_for_status().content
    return list(csv.DictReader(io.StringIO(body.decode("utf-8-sig", "replace"))))


def download_official_lists(client: httpx.Client, folders: dict[str, Path]) -> None:
    """Medicare's own facility lists, used to confirm that a listed place is real."""
    rows: list[dict[str, Any]] = []

    def provider_data(dataset_id: str, state_column: str = "State") -> list[dict[str, str]]:
        meta = client.get(CMS_DATASET_URL.format(dataset_id=dataset_id)).raise_for_status().json()
        found = read_csv_url(client, meta["distribution"][0]["downloadURL"])
        return [r for r in found if r[state_column] in folders]

    catalog = client.get(CMS_CATALOG_URL).raise_for_status().json()["dataset"]
    for category, title in ENROLLMENT_LISTS.items():
        phones = {}
        if category in PHONE_LISTS:
            dataset_id, ccn = PHONE_LISTS[category]
            phones = {r[ccn]: r["Telephone Number"] for r in provider_data(dataset_id)}
        for row in read_csv_url(client, latest_enrollment_url(catalog, title)):
            if row["STATE"] in folders:
                rows.append(
                    {
                        "state": row["STATE"],
                        "category": category,
                        "ccn": row["CCN"],
                        "npi": row["NPI"],
                        "name": row["DOING BUSINESS AS NAME"] or row["ORGANIZATION NAME"],
                        "address": row["ADDRESS LINE 1"],
                        "city": row["CITY"],
                        "zip": row["ZIP CODE"][:5],
                        "phone": row.get("TELEPHONE NUMBER") or phones.get(row["CCN"]),
                    }
                )

    centers = provider_data(SURGERY_CENTERS_ID)
    newest = max(r["Year"] for r in centers)
    for row in centers:
        if row["Year"] == newest:
            rows.append(
                {
                    "state": row["State"],
                    "category": "Surgery center",
                    "ccn": row["Facility ID"],
                    "npi": row["NPI"],
                    "name": row["Facility Name"],
                    "city": row["City/Town"],
                    "zip": row["ZIP Code"][:5],
                }
            )
    for row in provider_data(DIALYSIS_ID):
        rows.append(
            {
                "state": row["State"],
                "category": "Dialysis",
                "ccn": row["CMS Certification Number (CCN)"],
                "name": row["Facility Name"],
                "address": row["Address Line 1"],
                "city": row["City/Town"],
                "zip": row["ZIP Code"][:5],
                "phone": row["Telephone Number"],
            }
        )
    # The lists below have no usable NPI, so they are matched on address and name instead.
    for row in provider_data(SUPPLIERS_ID, "practicestate"):
        for category in ("Medical equipment", "Pharmacy"):
            rows.append(
                {
                    "state": row["practicestate"],
                    "category": category,
                    "ccn": row["provider_id"],
                    "name": f"{row['businessname']} / {row['practicename']}",
                    "address": row["practiceaddress1"],
                    "city": row["practicecity"],
                    "zip": row["practicezip9code"][:5],
                    "phone": row["telephonenumber"],
                }
            )
    for row in read_csv_url(client, latest_enrollment_url(catalog, LABS_TITLE)):
        if row["STATE_CD"] in folders and row["PGM_TRMNTN_CD"] == "00":  # still certified
            rows.append(
                {
                    "state": row["STATE_CD"],
                    "category": "Laboratory",
                    "ccn": row["PRVDR_NUM"],
                    "name": row["FAC_NAME"],
                    "address": row["ST_ADR"],
                    "city": row["CITY_NAME"],
                    "zip": row["ZIP_CD"][:5],
                    "phone": row["PHNE_NUM"],
                }
            )
    for row in read_csv_url(client, HEALTH_CENTERS_URL):
        if row["Site State Abbreviation"] in folders and row["Site Status Description"] == "Active":
            rows.append(
                {
                    "state": row["Site State Abbreviation"],
                    "category": "Health center",
                    "ccn": row["BPHC Assigned Number"],
                    "name": f"{row['Site Name']} / {row['Health Center Name']}",
                    "address": row["Site Address"],
                    "city": row["Site City"],
                    "zip": row["Site Postal Code"][:5],
                    "phone": row["Site Telephone Number"],
                }
            )

    columns = ["category", "ccn", "npi", "name", "address", "city", "zip", "phone"]
    for state, raw in folders.items():
        write_csv(raw / "official.csv", [r for r in rows if r["state"] == state], columns)


# ---------------------------------------------------------------- NPI registry


def download_registry(client: httpx.Client, folder: Path, today: date) -> Path:
    """The whole national registry, published monthly. One copy serves every state."""
    folder.mkdir(parents=True, exist_ok=True)
    month = today.replace(day=1)
    for _ in range(3):  # early in a month the newest file is still last month's
        target = folder / f"nppes_{month:%Y_%m}.zip"
        if target.exists():
            return target
        partial = target.with_suffix(".part")
        with client.stream("GET", REGISTRY_URL.format(month=f"{month:%B_%Y}")) as response:
            if response.status_code != 404:
                response.raise_for_status()
                with partial.open("wb") as out:
                    for chunk in response.iter_bytes(1_000_000):
                        out.write(chunk)
                partial.replace(target)
                return target
        month = (month - timedelta(days=1)).replace(day=1)
    raise RuntimeError("CMS has no recent NPI registry file")


def listed_npis(raw: Path, state: str) -> set[str]:
    """NPIs of every facility the insurers list at an address in this state."""
    wanted = set()
    for path in (raw / "facilities").rglob("*.jsonl"):
        with path.open(encoding="utf-8") as fh:
            for record in map(json.loads, fh):
                if any((a["state"] or "").strip().upper() == state for a in record["addresses"]):
                    wanted.add(record["npi"])
    return wanted


def price_file_npis(raw: Path) -> set[str]:
    with (raw / "price_npis.csv").open(encoding="utf-8") as fh:
        return {row["npi"] for row in csv.DictReader(fh)}


def registry_rows(archive: zipfile.ZipFile, prefix: str, wanted: set[str]) -> Iterator[dict]:
    """Rows for the wanted NPIs. Checks the start of each line first, which is much faster."""
    name = next(
        n for n in archive.namelist() if n.startswith(prefix) and "fileheader" not in n.lower()
    )
    with archive.open(name) as raw_file:
        lines = io.TextIOWrapper(raw_file, encoding="utf-8", errors="replace", newline="")
        header = next(csv.reader([next(lines)]))
        for line in lines:
            if line[1:11] in wanted:  # every row starts with "1234567890",
                yield dict(zip(header, next(csv.reader([line])), strict=False))


def simplify_registry_row(row: dict[str, str]) -> dict[str, Any]:
    slots = [n for n in range(1, 16) if row.get(f"Healthcare Provider Taxonomy Code_{n}")]
    switch = "Healthcare Provider Primary Taxonomy Switch_{}"
    main = next((n for n in slots if row.get(switch.format(n)) == "Y"), slots[0] if slots else 0)
    # A deactivated NPI keeps its row but loses its type; a reactivated one gets it back.
    return {
        "npi": row["NPI"],
        "is_active": bool(row["Entity Type Code"]),
        "is_organization": row["Entity Type Code"] == "2",
        "name": row["Provider Organization Name (Legal Business Name)"],
        "taxonomy_code": row.get(f"Healthcare Provider Taxonomy Code_{main}"),
        "places": [
            {
                "address": row["Provider First Line Business Practice Location Address"],
                "zip": row["Provider Business Practice Location Address Postal Code"][:5],
            }
        ],
        "city": row["Provider Business Practice Location Address City Name"],
        "state": row["Provider Business Practice Location Address State Name"],
        "phone": row["Provider Business Practice Location Address Telephone Number"],
    }


def extract_registry(archive_path: Path, folders: dict[str, Path]) -> None:
    """Save the registry's record, with every practice address, for each listed NPI.

    Price files list NPIs without an address, so theirs comes from here. Only organizations
    registered in the state are kept.
    """
    with ProcessPoolExecutor(min(4, len(folders))) as processes:
        listed = dict(
            zip(folders, processes.map(listed_npis, folders.values(), folders), strict=True)
        )
    priced = {state: price_file_npis(raw) for state, raw in folders.items()}
    wanted = set().union(*listed.values())
    extra = set().union(*priced.values()) - wanted
    with zipfile.ZipFile(archive_path) as archive:
        found = {
            row["NPI"]: simplify_registry_row(row)
            for row in registry_rows(archive, "npidata_pfile", wanted | extra)
            if row["NPI"] in wanted or row["Entity Type Code"] == "2"
        }
        for row in registry_rows(archive, "pl_pfile", set(found)):
            found[row["NPI"]]["places"].append(
                {
                    "address": row["Provider Secondary Practice Location Address- Address Line 1"],
                    "zip": row["Provider Secondary Practice Location Address - Postal Code"][:5],
                }
            )
    for state, raw in folders.items():
        with (raw / "nppes.jsonl").open("w", encoding="utf-8") as out:
            local = {n for n in priced[state] if n in found and found[n]["state"] == state}
            for npi in sorted(listed[state] | local):
                out.write(json.dumps(found.get(npi) or {"npi": npi, "places": []}) + "\n")
    print(f"  {len(wanted & set(found))} of {len(wanted)} NPIs are in the registry", flush=True)
