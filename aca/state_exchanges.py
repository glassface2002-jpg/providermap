"""States that run their own marketplace instead of using HealthCare.gov.

CMS lists their plans too, but later in the year and without naming the insurers or linking
to their directories. Those names and links are in state_exchange_insurers.csv. Georgia
publishes its own list, for the right year and with links, so it needs neither.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from pathlib import Path

import httpx

GEORGIA_PAGE = "https://georgiaaccess.gov/public-use-files/"
PUF_URL = "https://www.cms.gov/files/zip/{name}{year}.zip"
INSURERS = Path(__file__).with_name("state_exchange_insurers.csv")

# What CMS calls each state's file.
PUF_NAMES = {
    "CO": "coloradosbepuf",
    "DC": "districtofcolumbiapuf",
    "ID": "idahosbepuf",
    "IL": "illinoissbepuf",
    "KY": "kentuckysbepuf",
    "MD": "marylandsbepuf",
    "ME": "mainesbepuf",
    "NJ": "newjerseysbepuf",
    "NV": "nevadasbepuf",
    "PA": "pennsylvaniasbepuf",
    "VA": "virginiasbepuf",
    "WA": "washingtonsbepuf",
}
STATES = sorted([*PUF_NAMES, "GA"])


def plan_list_year(state: str, year: int) -> int:
    """The newest plan list there is. CMS has not published these states' 2027 lists yet."""
    return year - 1 if state in PUF_NAMES else year


def read_csv(body: bytes) -> list[dict[str, str]]:
    rows = csv.DictReader(io.StringIO(body.decode("utf-8-sig", "replace")))
    return [{str(k).strip(): (v or "").strip() for k, v in row.items() if k} for row in rows]


def georgia(client: httpx.Client, year: int) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Georgia's plan rows, in the same layout as the HealthCare.gov list, and its links."""
    page = client.get(GEORGIA_PAGE).raise_for_status().text

    def table(name: str) -> list[dict[str, str]]:
        link = re.search(rf'https://[^"\s]+/{name}-PUF_\d+_{year}[^"\s]*\.csv', page)
        if not link:
            raise RuntimeError(f"Georgia has no {year} {name} file")
        return read_csv(client.get(link[0]).raise_for_status().content)

    return table("PLAN"), {r["Issuer ID"]: r["URL Submitted"] for r in table("MR")}


def cms_state_plans(client: httpx.Client, state: str, year: int, folder: Path) -> list[dict]:
    """CMS's plan rows for one state, renamed to match the HealthCare.gov list."""
    saved = folder / f"{PUF_NAMES[state]}{year}.zip"
    if not saved.exists():
        body = client.get(PUF_URL.format(name=PUF_NAMES[state], year=year)).raise_for_status()
        folder.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(body.content)
    with zipfile.ZipFile(saved) as archive:
        name = next(n for n in archive.namelist() if re.search(r"Plans[^/]*\.csv$", n))
        rows = read_csv(archive.read(name))
    names = {i["issuer_id"]: i["issuer_name"] for i in insurers()}
    return [
        {
            "MarketCoverage": row["MARKET COVERAGE"],
            "DentalOnlyPlan": row["DENTAL ONLY PLAN"],
            "QHPNonQHPTypeId": row["QHP NONQHP TYPE ID"],
            "StateCode": state,
            "StandardComponentId": row["STANDARD COMPONENT ID"],
            "IssuerId": row["ISSUER ID"],
            "IssuerMarketPlaceMarketingName": names.get(row["ISSUER ID"], ""),
            "PlanMarketingName": row["PLAN MARKETING NAME"],
            "PlanType": row["PLAN TYPE"],
            "MetalLevel": row["METAL LEVEL"],
            "NetworkId": row["NETWORK ID"],
        }
        for row in rows
    ]


def insurers() -> list[dict[str, str]]:
    return read_csv(INSURERS.read_bytes())
