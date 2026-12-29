"""Price files, for insurers whose provider directory cannot be downloaded.

Federal rules make insurers publish what they pay each provider, as public files. They
prove a contract exists, but they give only an NPI, not a location, and they describe
today's network rather than next year's. So they are a backup for a missing directory,
and a facility found only here is never rated High.
"""

from __future__ import annotations

import csv
import itertools
import json
import re
import struct
import zlib
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from .download import new_client, write_csv

UHC_FILES_URL = "https://transparency-in-coverage.uhc.com/api/v1/uhc/blobs/"
UHC_INDEX = re.compile(
    r"_(United-?Healthcare[^_]*|Rocky-Mountain-Health-Maintenance[^_]*)_index\.json$", re.I
)
UHC_EXCHANGE_NETWORK = re.compile(r"NETWORKEXGN_in-network")  # its marketplace networks
BCBSNC_PAGE = "https://www.bluecrossnc.com/policies-best-practices/machine-readable-files"
BCBSNC_INDEX = re.compile(r"https://[^\s\"'<>]+_index\.json")
BCBSNC_ISSUER = "11512"
CIGNA_COLORADO = "https://www.cigna.com/static/mrf/co/latest.json"
ANTHEM_INDEX = (
    "https://antm-pt-prod-dataz-nogbd-nophi-us-east1.s3.amazonaws.com/anthem/"
    "{month}_anthem_index.json.gz"
)
# Some price files mix marketplace and employer networks, but tag each provider with its networks.
# These are the tags to keep, by insurer and network ID. Anthem links every plan to every file.
ANTHEM_FILE = re.compile(r"/(CO_\w+|NV_\w+|VA_(HXDH|JBKY)\w+)\.json")
NETWORKS = {
    ("76680", "CON002"): "CO HMO MOUNTAIN ENHANCED STANDARD",
    ("76680", "CON003"): "CO HMO MOUNTAIN ENHANCED",
    ("76680", "CON004"): "CO HMO PATHWAY STANDARD|CO PATHWAY ISG ACUTE",
    ("76680", "CON005"): "CO HMO PATHWAY NON-HPN|CO PATHWAY ISG ACUTE",
    ("76680", "CON007"): "CO HMO PATHWAY ESSENTIALS",
    ("76680", "CON008"): "CO HMO PATHWAY ESSENTIALS STANDARD",
    ("60156", "NVN001"): "NV HMO PATHWAY X GK ON-EXCH",
    ("11765", "NVN001"): "NV HMO BATTLE BORN NETWORK",
    ("11765", "NVN002"): "NV HMO BATTLE BORN NETWORK",
    ("88380", "VAN001"): "HK II .+",
    ("88380", "VAN002"): "HK II .+",
    ("23371", "WAN001"): "KPNW NETWORK",
}
# Dental networks, and other companies' networks rented for members who travel.
OTHER_NETWORK = re.compile(
    r"_Dental_|Aetna-Signature|UNITEDHEALTHCARE-OPTIONS|_\d{3}_\d\d[A-Z]\d_", re.I
)

# Index pages with a new name every month.
MONTHLY_INDEXES = [
    "https://healthy.kaiserpermanente.org/pricing/innetwork/co/{month}_KFHP-CO_index.json",
    "https://healthy.kaiserpermanente.org/pricing/innetwork/ga/{month}_KFHP-GA_index.json",
    "https://healthy.kaiserpermanente.org/pricing/innetwork/ma/{month}_KFHP-MA_index.json",
    "https://healthy.kaiserpermanente.org/pricing/innetwork/nw/{month}_KFHP-NW_index.json",
    "https://content.upmchp.com/publicweb/table-of-contents/{month}_UPMC-Health-Plan_index.json",
    "https://mrfproddestinationdata.blob.core.windows.net/sentara-mrf-output/"
    "{month}_Sentara-INN_index.json",
    "https://eusprdtransparencymrfp32.blob.core.windows.net/hphc/"
    "{month}_Harvard-Pilgrim-Health-Care-Inc-HPHC_index.json",
    "https://mrf.modahealth.com/mrf/Moda/{month}_moda_ModaSelect_index.json",
]

NPI_LIST = re.compile(rb'"npi"\s*:\s*\[([^\]]*)\]')
UPDATED = re.compile(rb'"last_updated_on"\s*:\s*"([0-9-]{10})"')
NETWORK_NAMES = re.compile(rb'"network_name"\s*:\s*\[([^\]]*)\]')
PRICES_START = re.compile(rb'"in_network"\s*:')


def unpack(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """The plain text of a stream that may be a zip file, a gzip file or neither."""
    chunks = iter(chunks)
    start = b""
    while len(start) < 1000 and (chunk := next(chunks, b"")):
        start += chunk
    if start[:4] == b"PK\x03\x04":  # a zip file: skip its header and read the first file in it
        name, extra = struct.unpack("<HH", start[26:30])
        part = zlib.decompressobj(-15)
        yield part.decompress(start[30 + name + extra :])
        for chunk in chunks:
            yield part.decompress(chunk)
    elif start[:2] == b"\x1f\x8b":
        yield from unzip(itertools.chain([start], chunks))
    else:
        yield start
        yield from chunks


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
        # Keep a list that is still open, however long, and a little text for the searches.
        open_list = buffer.rfind(b'"npi"', last)
        buffer = buffer[open_list if open_list >= 0 else max(last, len(buffer) - 1000) :]
    raise ValueError("empty file" if not npis else "file ended early")


def read_networks(chunks: Iterable[bytes], networks: set[str]) -> tuple[dict[str, set[str]], str]:
    """Like read_providers, but the NPIs of each wanted network, by the names it goes under."""
    found: dict[str, set[str]] = {network: set() for network in networks}
    updated = ""
    start = b'"provider_group_id"'  # opens each entry of the provider list
    buffer = b""
    for chunk in chunks:
        buffer += chunk
        if not updated and (date_found := UPDATED.search(buffer)):
            updated = date_found[1].decode()
        end = PRICES_START.search(buffer)
        entries = (buffer[: end.start()] if end else buffer).split(start)
        for entry in entries if end else entries[:-1]:
            names = NETWORK_NAMES.search(entry)
            if names:
                npis = set(re.findall(r"\d{10}", b" ".join(NPI_LIST.findall(entry)).decode()))
                tags = re.findall(r'"([^"]+)"', names[1].decode())
                for network, members in found.items():
                    if any(re.fullmatch(network, tag) for tag in tags):
                        members |= npis
        if end:
            if not all(found.values()):
                raise ValueError("a network is not in this file")
            return found, updated
        buffer = start + entries[-1] if len(entries) > 1 else buffer
    raise ValueError("file ended early")


def download_providers(url: str, networks: set[str]) -> dict[str, Any]:
    """NPIs in one price file, for each network wanted from it. An empty name means everyone."""
    result: dict[str, Any] = {"url": url, "status": "", "updated": "", "npis": {}}
    with new_client() as client:
        for _attempt in range(3):
            try:
                with client.stream("GET", url) as response:
                    response.raise_for_status()
                    chunks = unpack(response.iter_raw(1_000_000))
                    if networks == {""}:
                        npis, result["updated"] = read_providers(chunks)
                        result["npis"] = {"": npis}
                    else:
                        result["npis"], result["updated"] = read_networks(chunks, networks)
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
        urls = {
            f["location"]
            for f in group.get("in_network_files") or []
            if not OTHER_NETWORK.search(f["location"].split("?")[0])
        }
        for plan in group.get("reporting_plans") or []:
            if plan.get("plan_market_type") == "individual":
                files.setdefault(str(plan["plan_id"])[:14], set()).update(urls)
    return files


def anthem_index(client: httpx.Client, folder: Path, month: str) -> dict[str, set[str]]:
    """Anthem's index is 12 GB, so only its individual plans are kept, in a small file."""
    saved = folder / f"anthem_{month}.json"
    if not saved.exists():
        groups = []
        with client.stream("GET", ANTHEM_INDEX.format(month=month)) as response:
            response.raise_for_status()
            for text in index_groups(unzip(response.iter_raw(1_000_000))):
                group = json.loads(text)
                group["reporting_plans"] = [
                    p for p in group["reporting_plans"] if p["plan_market_type"] == "individual"
                ]
                groups.append(group)
        folder.mkdir(parents=True, exist_ok=True)
        saved.write_text(json.dumps({"reporting_structure": groups}), encoding="utf-8")
    return network_files(json.loads(saved.read_text(encoding="utf-8")))


def index_groups(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """The groups of a huge index that hold an individual plan, one at a time."""
    start, individual = b'{"reporting_plans"', b'"plan_market_type":"individual"'
    buffer, inside = b"", False
    for chunk in chunks:
        *finished, buffer = (buffer + chunk).split(start)
        for text in finished:
            if inside and individual in text:
                yield start + text.rstrip(b", \r\n")
            inside = True
    if not buffer.rstrip().endswith(b"]}"):
        raise ValueError("file ended early")
    if inside and individual in buffer:
        yield start + buffer.rstrip()[:-2].rstrip()


def find_files(client: httpx.Client, shared: Path) -> dict[str, set[str]]:
    """Every price file we can use, by the ID its index gives: a plan, a product or an insurer."""
    files: dict[str, set[str]] = {}

    def add(found: dict[str, set[str]]) -> None:
        for plan, urls in found.items():
            files.setdefault(plan, set()).update(urls)

    def read(url: str) -> dict[str, set[str]]:
        return network_files(client.get(url).raise_for_status().json())

    listing = client.get(UHC_FILES_URL).raise_for_status().json()["blobs"]
    pages = [b["downloadUrl"] for b in listing if UHC_INDEX.search(b["name"])]
    with ThreadPoolExecutor(8) as pool:
        for found in pool.map(read, pages):
            kept = {p: {u for u in f if UHC_EXCHANGE_NETWORK.search(u)} for p, f in found.items()}
            add({plan: urls for plan, urls in kept.items() if urls})

    link = BCBSNC_INDEX.search(client.get(BCBSNC_PAGE).raise_for_status().text)
    if link:
        add({p: urls for p, urls in read(link[0]).items() if p.startswith(BCBSNC_ISSUER)})

    month = date.today().replace(day=1).isoformat()
    cigna = client.get(CIGNA_COLORADO).raise_for_status().json()
    indexes = [
        f["url"] for group in cigna["mrfs"] if group["kind"] == "TOC" for f in group["files"]
    ]
    for url in indexes + [url.format(month=month) for url in MONTHLY_INDEXES]:
        try:
            add(read(url))
        except (httpx.HTTPError, ValueError) as exc:  # one insurer's bad day costs only itself
            print(f"  no index at {url.split('?')[0]}: {exc!r}"[:160], flush=True)
    try:
        for plan, urls in anthem_index(client, shared, month).items():
            add({plan: {u for u in urls if ANTHEM_FILE.search(u.split("?")[0])}})
    except (httpx.HTTPError, ValueError) as exc:
        print(f"  no Anthem index: {exc!r}"[:160], flush=True)
    return files


def is_current(path: Path, years: set[int]) -> bool:
    """Whether a saved directory file lists anyone for one of these plan years."""
    with path.open(encoding="utf-8") as fh:
        return any(years & set(p["years"]) for line in fh for p in json.loads(line)["plans"])


def blocked_plans(raw: Path, years: set[int]) -> list[dict[str, str]]:
    """Plans of insurers with no directory file that worked and is up to date."""
    with (raw / "plans.csv").open(encoding="utf-8") as fh:
        plans = list(csv.DictReader(fh))
    loaded = {
        issuer
        for issuer in {plan["issuer_id"] for plan in plans}
        if any(is_current(p, years) for p in (raw / "facilities" / issuer).glob("*.jsonl"))
    }
    return [plan for plan in plans if plan["issuer_id"] not in loaded]


def download_price_files(
    client: httpx.Client,
    folders: dict[str, Path],
    years: dict[str, set[int]],
    shared: Path,
    workers: int = 4,
) -> None:
    """Save, per state, which NPIs each price file lists and which plans it belongs to."""
    files = find_files(client, shared)
    uses: dict[str, list[dict[str, str]]] = {}
    for state, raw in folders.items():
        uses[state] = [
            {
                "issuer_id": plan["issuer_id"],
                "plan_id": plan["plan_id"],
                "link": url,
                "network": name,
            }
            for plan in blocked_plans(raw, years[state])
            for url in sorted(
                set().union(*(files.get(plan["plan_id"][:n], ()) for n in (5, 10, 14)))
            )
            if (name := network_name(url, plan)) is not None
        ]
    wanted: dict[str, set[str]] = {}
    for use in itertools.chain(*uses.values()):
        wanted.setdefault(use["link"], set()).add(use["network"])
    results: dict[str, dict[str, Any]] = {}
    with ProcessPoolExecutor(workers) as processes:
        for result in processes.map(download_providers, wanted, wanted.values()):
            results[result["url"]] = result
            counts = {name: len(npis) for name, npis in result["npis"].items()}
            print(
                f"  {short_link(result['url'], '')[-90:]} {result['status']}: {counts} NPIs",
                flush=True,
            )
    for state, raw in folders.items():
        found: dict[str, tuple[str, str]] = {}
        for use in uses[state]:
            use["url"] = short_link(use["link"], use["network"])
            use["last_updated_on"] = results[use["link"]]["updated"]
            found[use["url"]] = (use["link"], use["network"])
        write_csv(
            raw / "price_plans.csv", uses[state], ["issuer_id", "plan_id", "url", "last_updated_on"]
        )
        npis = {url: results[link]["npis"].get(name, set()) for url, (link, name) in found.items()}
        write_csv(
            raw / "price_npis.csv",
            [{"url": url, "npi": npi} for url in sorted(npis) for npi in sorted(npis[url])],
            ["url", "npi"],
        )
        write_csv(
            raw / "price_sources.csv",
            [
                {
                    "issuer_id": issuer,
                    "url": url,
                    "status": results[found[url][0]]["status"],
                    "records": len(npis[url]),
                }
                for issuer, url in sorted({(use["issuer_id"], use["url"]) for use in uses[state]})
            ],
            ["issuer_id", "url", "status", "records", "kept"],
        )


def network_name(url: str, plan: dict[str, str]) -> str | None:
    """Which network to read from this file: all of it (""), or nothing if we cannot tell."""
    everyone = None if ANTHEM_FILE.search(url.split("?")[0]) else ""
    return NETWORKS.get((plan["issuer_id"], plan["network_id"]), everyone)


def short_link(url: str, network: str) -> str:
    """The link without its expiring signature, plus the network read from it."""
    return url.split("?")[0] + (f"#{network}" if network else "")
