"""Price files, for insurers whose provider directory cannot be downloaded.

Federal rules make insurers publish what they pay each provider, as public files. They
prove a contract exists, but they give only an NPI, not a location, and they describe
today's network rather than next year's. So they are a backup for a missing directory,
and a facility found only here is never rated High.
"""

from __future__ import annotations

import csv
import re
import zlib
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from .download import new_client, write_csv

UHC_FILES_URL = "https://transparency-in-coverage.uhc.com/api/v1/uhc/blobs/"
UHC_INDEX = re.compile(r"_United-?Healthcare[^_]*_index\.json$", re.I)
UHC_EXCHANGE_NETWORK = re.compile(r"NETWORKEXGN_in-network")  # its marketplace networks
BCBSNC_PAGE = "https://www.bluecrossnc.com/policies-best-practices/machine-readable-files"
BCBSNC_INDEX = re.compile(r"https://[^\s\"'<>]+_index\.json")
BCBSNC_ISSUER = "11512"

NPI_LIST = re.compile(rb'"npi"\s*:\s*\[([^\]]*)\]')
UPDATED = re.compile(rb'"last_updated_on"\s*:\s*"([0-9-]{10})"')
PRICES_START = re.compile(rb'"in_network"\s*:')


def unzip(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Decompress a gzip stream, including files made of several gzip parts in a row."""
    part = zlib.decompressobj(31)
    for chunk in chunks:
        while chunk:
            yield part.decompress(chunk)
            chunk = part.unused_data
            if part.eof:
                part = zlib.decompressobj(31)


def read_providers(chunks: Iterable[bytes]) -> tuple[set[str], str]:
    """NPIs and update date from the provider list at the start of a price file.

    Stops where the prices begin, which skips nearly all of the file. Raises ``ValueError``
    if that point is never reached, so a cut-off list can never pass for a complete one.
    """
    npis: set[str] = set()
    updated = ""
    buffer = b""
    for chunk in chunks:
        buffer += chunk
        if not updated and (found := UPDATED.search(buffer)):
            updated = found[1].decode()
        end = PRICES_START.search(buffer)
        text = buffer[: end.start()] if end else buffer
        last = 0
        for match in NPI_LIST.finditer(text):
            npis.update(re.findall(r"\d{10}", match[1].decode()))
            last = match.end()
        if end:
            if not npis:
                raise ValueError("no providers before the prices")
            return npis, updated
        buffer = buffer[max(last, len(buffer) - 100_000) :]
    raise ValueError("empty file" if not npis else "file ended early")


def download_providers(url: str) -> dict[str, Any]:
    result: dict[str, Any] = {"url": url, "status": "", "updated": "", "npis": set()}
    with new_client() as client:
        for _attempt in range(3):
            try:
                with client.stream("GET", url) as response:
                    response.raise_for_status()
                    chunks = response.iter_raw(1_000_000)
                    if url.endswith(".gz"):
                        chunks = unzip(chunks)
                    result["npis"], result["updated"] = read_providers(chunks)
                result["status"] = "ok"
                break
            except httpx.HTTPStatusError as exc:
                result["status"] = f"http {exc.response.status_code}"
                break
            except zlib.error:
                result["status"] = "not a readable price file"
            except (httpx.HTTPError, ValueError) as exc:
                result["status"] = f"{type(exc).__name__}: {exc}"[:120]
    return result


def network_files(index: dict[str, Any]) -> dict[str, set[str]]:
    """Which in-network files an index page gives for each individual plan or product ID."""
    files: dict[str, set[str]] = {}
    for group in index.get("reporting_structure") or []:
        urls = {f["location"] for f in group.get("in_network_files") or []}
        for plan in group.get("reporting_plans") or []:
            if plan.get("plan_market_type") == "individual":
                files.setdefault(str(plan["plan_id"])[:14], set()).update(urls)
    return files


def find_files(client: httpx.Client) -> dict[str, set[str]]:
    """Every price file we can use, by plan ID (Blue Cross NC) or product ID (United)."""
    files: dict[str, set[str]] = {}
    listing = client.get(UHC_FILES_URL).raise_for_status().json()["blobs"]
    pages = [b["downloadUrl"] for b in listing if UHC_INDEX.search(b["name"])]
    with ThreadPoolExecutor(8) as pool:
        indexes = list(pool.map(lambda u: client.get(u).raise_for_status().json(), pages))
    for index in indexes:
        for plan, urls in network_files(index).items():
            urls = {u for u in urls if UHC_EXCHANGE_NETWORK.search(u)}
            if urls:
                files.setdefault(plan, set()).update(urls)

    page = client.get(BCBSNC_PAGE).raise_for_status().text
    link = BCBSNC_INDEX.search(page)
    if link:
        index = client.get(link[0]).raise_for_status().json()
        for plan, urls in network_files(index).items():
            if plan.startswith(BCBSNC_ISSUER):
                files.setdefault(plan, set()).update(urls)
    return files


def blocked_plans(raw: Path) -> list[dict[str, str]]:
    """Plans of insurers with no directory file that worked."""
    with (raw / "source_files.csv").open(encoding="utf-8") as fh:
        loaded = {row["issuer_id"] for row in csv.DictReader(fh) if row["status"] == "ok"}
    with (raw / "plans.csv").open(encoding="utf-8") as fh:
        return [plan for plan in csv.DictReader(fh) if plan["issuer_id"] not in loaded]


def download_price_files(client: httpx.Client, folders: dict[str, Path], workers: int = 8) -> None:
    """Save, per state, which NPIs each price file lists and which plans it belongs to."""
    files = find_files(client)
    uses: dict[str, list[dict[str, str]]] = {}
    for state, raw in folders.items():
        uses[state] = [
            {"issuer_id": plan["issuer_id"], "plan_id": plan["plan_id"], "url": url}
            for plan in blocked_plans(raw)
            for url in sorted(
                files.get(plan["plan_id"], set()) | files.get(plan["plan_id"][:10], set())
            )
        ]
    urls = sorted({use["url"] for rows in uses.values() for use in rows})
    results: dict[str, dict[str, Any]] = {}
    with ProcessPoolExecutor(workers) as processes:
        for result in processes.map(download_providers, urls):
            results[result["url"]] = result
            print(
                f"  {result['url'].split('/')[-1][:90]} {result['status']}: "
                f"{len(result['npis'])} NPIs",
                flush=True,
            )
    for state, raw in folders.items():
        for use in uses[state]:
            use["last_updated_on"] = results[use["url"]]["updated"]
        state_urls = sorted({use["url"] for use in uses[state]})
        write_csv(
            raw / "price_plans.csv", uses[state], ["issuer_id", "plan_id", "url", "last_updated_on"]
        )
        write_csv(
            raw / "price_npis.csv",
            [{"url": u, "npi": npi} for u in state_urls for npi in sorted(results[u]["npis"])],
            ["url", "npi"],
        )
        owners = sorted({(use["issuer_id"], use["url"]) for use in uses[state]})
        write_csv(
            raw / "price_sources.csv",
            [
                {
                    "issuer_id": issuer,
                    "url": url,
                    "status": results[url]["status"],
                    "records": len(results[url]["npis"]),
                }
                for issuer, url in owners
            ],
            ["issuer_id", "url", "status", "records", "kept"],
        )
