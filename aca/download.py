"""Step 1: download everything the ACA database is built from.

Insurer files are huge (gigabytes) and mostly about other states or individual
doctors, so each one is read as a stream and only the facility records for this
state's plans are saved.
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import openpyxl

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
SURGERY_CENTERS_ID = "4jcv-atw7"
DIALYSIS_ID = "23ew-n7w9"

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


def plan_states(record: dict[str, Any]) -> set[str]:
    """States of a record's plans: a plan ID is a 5-digit insurer, the state, then a number."""
    return {str(p.get("plan_id", ""))[5:7] for p in record.get("plans") or []}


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


def download_plans(client: httpx.Client, raw: Path, state: str, year: int) -> None:
    """CMS's own list of plans and of each insurer's directory link."""
    body = client.get(PUF_URL.format(year=year, name="plan-attributes-puf")).raise_for_status()
    with zipfile.ZipFile(io.BytesIO(body.content)) as archive:
        name = next(n for n in archive.namelist() if n.lower().endswith(".csv"))
        text = archive.read(name).decode("utf-8-sig", "replace")
    plans = {
        row["StandardComponentId"]: {
            "plan_id": row["StandardComponentId"],
            "issuer_id": row["IssuerId"],
            "issuer_name": row["IssuerMarketPlaceMarketingName"],
            "plan_name": row["PlanMarketingName"],
            "plan_type": row["PlanType"],
            "metal_level": row["MetalLevel"],
            "network_id": row["NetworkId"],
        }
        for row in csv.DictReader(io.StringIO(text))
        if row["StateCode"] == state
        and row["MarketCoverage"] == "Individual"
        and row["DentalOnlyPlan"] == "No"
        and row["QHPNonQHPTypeId"] in ("Both", "On the Exchange")
    }
    if not plans:
        raise RuntimeError(f"CMS lists no {year} medical plans for {state}")
    write_csv(raw / "plans.csv", list(plans.values()), list(next(iter(plans.values()))))

    body = client.get(PUF_URL.format(year=year, name="machine-readable-url-puf")).raise_for_status()
    with zipfile.ZipFile(io.BytesIO(body.content)) as archive:
        name = next(n for n in archive.namelist() if n.lower().endswith(".xlsx"))
        book = openpyxl.load_workbook(io.BytesIO(archive.read(name)), read_only=True)
    links = {}
    for sheet in book.worksheets:
        for cells in sheet.iter_rows(values_only=True):
            values = [str(v).strip() for v in cells if v is not None]
            url = next((v for v in values if v.lower().startswith("http")), None)
            issuer = next((v for v in values if re.fullmatch(r"\d{5}", v)), None)
            if url and issuer and state in values:
                links[issuer] = url

    issuers = {p["issuer_id"]: p["issuer_name"] for p in plans.values()}
    write_csv(
        raw / "issuers.csv",
        [{"issuer_id": i, "issuer_name": n, "index_url": links.get(i)} for i, n in issuers.items()],
        ["issuer_id", "issuer_name", "index_url"],
    )


def download_provider_file(
    client: httpx.Client, url: str, target: Path, issuer: str, *, state: str
) -> dict[str, Any]:
    """Stream one insurer file and save its facilities. Finished files are not re-read."""
    log_path = target.with_suffix(".log.json")
    if log_path.exists():
        saved: dict[str, Any] = json.loads(log_path.read_text(encoding="utf-8"))
        if saved["status"].startswith(("ok", "skipped")):
            return saved
    result: dict[str, Any] = {
        "issuer_id": issuer,
        "url": url,
        "status": "",
        "records": 0,
        "kept": 0,
    }
    for _attempt in range(3):
        result.update(records=0, kept=0)
        try:
            with (
                client.stream("GET", url) as response,
                target.open("w", encoding="utf-8") as out,
            ):
                response.raise_for_status()
                states: set[str] = set()
                result["status"] = "ok"
                for record in iter_records(response.iter_text(chunk_size=1_000_000)):
                    result["records"] += 1
                    kept = facility_for_state(record, issuer, state)
                    if kept:
                        result["kept"] += 1
                        out.write(json.dumps(kept) + "\n")
                    if result["records"] <= ONE_STATE_SAMPLE:
                        states |= plan_states(record)
                    elif len(states) == 1 and state not in states:
                        result["status"] = f"skipped, only lists {states.pop()}"
                        break
            break
        except httpx.HTTPStatusError as exc:
            result["status"] = f"http {exc.response.status_code}"
            break  # the insurer said no, so do not push
        except (httpx.HTTPError, ValueError) as exc:
            result["status"] = f"{type(exc).__name__}: {exc}"[:120]
    if not result["status"].startswith(("ok", "skipped")):
        target.unlink(missing_ok=True)  # never keep half a file
    log_path.write_text(json.dumps(result), encoding="utf-8")
    return result


def download_facilities(client: httpx.Client, raw: Path, state: str, workers: int = 12) -> None:
    with (raw / "issuers.csv").open(encoding="utf-8") as fh:
        issuers = list(csv.DictReader(fh))
    log: list[dict[str, Any]] = []
    jobs: list[tuple[str, Path, str]] = []
    for issuer in issuers:
        issuer_id, index_url = issuer["issuer_id"], issuer["index_url"]
        try:
            if not index_url:
                raise ValueError("no link in the CMS list")
            response = client.get(index_url)
            response.raise_for_status()
            urls = json.loads(response.content.decode("utf-8-sig"))["provider_urls"]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            status = (
                f"http {exc.response.status_code}"
                if isinstance(exc, httpx.HTTPStatusError)
                else f"{type(exc).__name__}: {exc}"[:120]
            )
            log.append({"issuer_id": issuer_id, "url": index_url, "status": status})
            continue
        folder = raw / "facilities" / issuer_id
        folder.mkdir(parents=True, exist_ok=True)
        for number, url in enumerate(dict.fromkeys(u.strip() for u in urls)):
            if PEOPLE_ONLY_FILE.search(url):
                log.append({"issuer_id": issuer_id, "url": url, "status": "skipped, people only"})
            else:
                jobs.append((url, folder / f"{number:04}.jsonl", issuer_id))

    with ThreadPoolExecutor(workers) as pool:
        for result in pool.map(lambda job: download_provider_file(client, *job, state=state), jobs):
            log.append(result)
            print(f"  {result['issuer_id']} {result['status']}: kept {result['kept']}", flush=True)
    write_csv(raw / "source_files.csv", log, ["issuer_id", "url", "status", "records", "kept"])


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


def download_official_lists(client: httpx.Client, raw: Path, state: str) -> None:
    """Medicare's own facility lists, used to confirm that a listed place is real."""
    rows: list[dict[str, Any]] = []
    catalog = client.get(CMS_CATALOG_URL).raise_for_status().json()["dataset"]
    for category, title in ENROLLMENT_LISTS.items():
        for row in read_csv_url(client, latest_enrollment_url(catalog, title)):
            if row["STATE"] == state:
                rows.append(
                    {
                        "category": category,
                        "ccn": row["CCN"],
                        "npi": row["NPI"],
                        "name": row["DOING BUSINESS AS NAME"] or row["ORGANIZATION NAME"],
                        "address": row["ADDRESS LINE 1"],
                        "city": row["CITY"],
                        "zip": row["ZIP CODE"][:5],
                    }
                )

    def provider_data(dataset_id: str) -> list[dict[str, str]]:
        meta = client.get(CMS_DATASET_URL.format(dataset_id=dataset_id)).raise_for_status().json()
        found = read_csv_url(client, meta["distribution"][0]["downloadURL"])
        return [r for r in found if r["State"] == state]

    centers = provider_data(SURGERY_CENTERS_ID)
    newest = max(r["Year"] for r in centers)
    for row in centers:
        if row["Year"] == newest:
            rows.append(
                {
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
                "category": "Dialysis",
                "ccn": row["CMS Certification Number (CCN)"],
                "name": row["Facility Name"],
                "address": row["Address Line 1"],
                "city": row["City/Town"],
                "zip": row["ZIP Code"][:5],
            }
        )
    write_csv(
        raw / "official.csv", rows, ["category", "ccn", "npi", "name", "address", "city", "zip"]
    )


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
    }


def extract_registry(archive_path: Path, raw: Path, state: str) -> None:
    """Save the registry's record, with every practice address, for each listed NPI."""
    wanted = listed_npis(raw, state)
    with zipfile.ZipFile(archive_path) as archive:
        found = {
            row["NPI"]: simplify_registry_row(row)
            for row in registry_rows(archive, "npidata_pfile", wanted)
        }
        for row in registry_rows(archive, "pl_pfile", wanted & set(found)):
            found[row["NPI"]]["places"].append(
                {
                    "address": row["Provider Secondary Practice Location Address- Address Line 1"],
                    "zip": row["Provider Secondary Practice Location Address - Postal Code"][:5],
                }
            )
    with (raw / "nppes.jsonl").open("w", encoding="utf-8") as out:
        for npi in sorted(wanted):
            out.write(json.dumps(found.get(npi) or {"npi": npi, "places": []}) + "\n")
    print(f"  {len(found)} of {len(wanted)} NPIs are in the registry", flush=True)
