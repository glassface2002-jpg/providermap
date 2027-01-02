"""Hospitals' own price files, which show the hospital's side of an insurer contract.

Every hospital must publish its prices by insurer and plan, and list the file in cms-hpt.txt on
its website. When a hospital names an insurer's marketplace plan, and that insurer's directory
lists the hospital, both sides agree. Many hospitals only write "All commercial plans", which
does not count, so a hospital that is not confirmed is not necessarily out of network.
"""

from __future__ import annotations

import codecs
import csv
import itertools
import re
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from .download import new_client, write_csv
from .price_files import unpack

SITES = Path(__file__).with_name("hospital_sites.csv")
MAX_BYTES = 1_200_000_000  # one hospital's file is far bigger than the rest

MARKETPLACE = re.compile(r"exchang|\bexch\b|market ?place|\baca\b|\bhix\b|\bqhp\b|\bifp\b", re.I)
NOT_MARKETPLACE = re.compile(
    r"medicare|\bmcr\b|medicaid|\bmcd\b|ahcccs|advantage|\badv\b|dual|veteran|work(ers)? ?comp"
    r"|tricare|federal|\bchip\b|new mexico",
    re.I,
)
# How hospitals write each marketplace insurer's name, and words that mean its marketplace
# plans without saying so. Blue Cross's directory calls one of its marketplace networks
# Neighborhood. Health Choice is part of Blue Cross.
INSURERS = {
    "AZ": {
        "13877": (r"oscar", None),
        "40702": (r"united ?health|\buhc\b", None),
        "53901": (r"blue ?cross|bcbs|bxbs|\bbc of az|health ?choice", r"neighborhood"),
        "68445": (r"antidote", None),
        "85533": (r"imperial", None),
        "91450": (r"ambetter|celtic|\b(az|arizona) complete|health ?net\b", r"ambetter"),
    }
}

NPI = re.compile(r"\b[12]\d{9}\b")
DATE = re.compile(r"\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4}")
JSON_PLANS = [
    re.compile(r'"(payer)_name"\s*:\s*"([^"]*)"\s*,\s*"plan_name"\s*:\s*"([^"]*)"'),
    re.compile(r'"(plan)_name"\s*:\s*"([^"]*)"\s*,\s*"payer_name"\s*:\s*"([^"]*)"'),
]


def marketplace_insurer(state: str, payer: str, plan: str) -> str | None:
    """The insurer ID, if this is clearly one of that insurer's marketplace plans."""
    words = f"{payer} {plan}".replace("_", " ")
    if NOT_MARKETPLACE.search(words):
        return None
    for issuer, (name, own_words) in INSURERS[state].items():
        clear = MARKETPLACE.search(words) or (own_words and re.search(own_words, words, re.I))
        if clear and re.search(name, words, re.I):
            return issuer
    return None


def file_links(index: str) -> list[str]:
    """The price file links in a cms-hpt.txt page."""
    return list(dict.fromkeys(re.findall(r"^\s*mrf-url\s*:\s*(\S+)", index, re.I | re.M)))


def find_files(website: str) -> list[str]:
    with new_client() as client:
        for host in (f"www.{website}", website) * 3:  # some sites fail now and then
            try:
                links = file_links(client.get(f"https://{host}/cms-hpt.txt").text)
            except httpx.HTTPError:
                continue
            if links:
                return links
    print(f"  {website}: no cms-hpt.txt", flush=True)
    return []


def has_price(value: str) -> bool:
    return bool(re.search(r"[1-9]", value))


def read_plans(text: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Each insurer and plan a file has a price for. Files come in three layouts."""
    text = iter(text)
    start = next(text, "")
    if start.lstrip()[:1] == "{":
        yield from read_json_plans(itertools.chain([start], text))
        return
    rows = csv.reader(lines(itertools.chain([start], text)))
    header: list[str] = []
    for row in itertools.islice(rows, 6):  # two or more lines about the hospital come first
        header = [cell.strip() for cell in row]
        if "description" in [cell.lower() for cell in header]:
            break
    names = [cell.lower() for cell in header]
    if "payer_name" in names:  # one row per plan
        payer, plan = names.index("payer_name"), names.index("plan_name")
        prices = [i for i, n in enumerate(names) if n.startswith("standard_charge|negotiated")]
        for row in rows:
            if len(row) == len(names) and any(has_price(row[i]) for i in prices):
                yield row[payer].strip(), row[plan].strip()
    else:  # a few columns per plan
        columns = {
            i: (parts[1].strip(), parts[2].strip())
            for i, name in enumerate(header)
            if len(parts := name.split("|")) >= 4 and parts[-1].strip().startswith("negotiated")
        }
        for row in rows:
            for i in [i for i in columns if i < len(row) and has_price(row[i])]:
                yield columns.pop(i)
            if not columns:
                return


def read_json_plans(text: Iterable[str]) -> Iterator[tuple[str, str]]:
    buffer = ""
    for chunk in text:
        buffer += chunk
        end = 0
        for pattern in JSON_PLANS:
            for match in pattern.finditer(buffer):
                first, second = match[2], match[3]
                yield (first, second) if match[1] == "payer" else (second, first)
                end = max(end, match.end())
        buffer = buffer[max(end, len(buffer) - 2000) :]  # a pair can be cut in two


def lines(text: Iterable[str]) -> Iterator[str]:
    rest = ""
    for chunk in text:
        *whole, rest = (rest + chunk).split("\n")
        yield from (line + "\n" for line in whole)
    yield rest


def decode(chunks: Iterable[bytes]) -> Iterator[str]:
    decoder = codecs.getincrementaldecoder("utf-8-sig")("replace")
    for chunk in chunks:
        yield decoder.decode(chunk)


def read_hospital(job: tuple[str, str, set[str]]) -> list[dict[str, Any]]:
    """The marketplace plans in one file, if it belongs to one of the state's hospitals."""
    state, url, hospitals = job
    csv.field_size_limit(100_000_000)
    found: dict[str, set[str]] = {}
    try:
        with new_client() as client, client.stream("GET", url) as response:
            response.raise_for_status()
            chunks = unpack(response.iter_bytes(1_000_000))
            text = decode(itertools.islice(chunks, MAX_BYTES // 1_000_000))
            start = next(text, "")
            about = start[:5000]  # the hospital's details are at the top, or in the link
            npis = {n for n in NPI.findall(f"{url.replace('_', ' ')} {about}") if n in hospitals}
            if not npis:
                return []
            updated = DATE.search(about)
            for payer, plan in set(read_plans(itertools.chain([start], text))):
                if issuer := marketplace_insurer(state, payer, plan):
                    found.setdefault(issuer, set()).add(f"{payer} | {plan}")
    except (httpx.HTTPError, ValueError, StopIteration, csv.Error) as exc:
        print(f"  {url[:120]} {type(exc).__name__}", flush=True)
        return []
    print(f"  {url.split('/')[-1][:70]} ok: {len(found)} marketplace insurers", flush=True)
    return [
        {
            "npi": npi,
            "issuer_id": issuer,
            "hospital_wording": "; ".join(sorted(wording)),
            "file_date": updated[0] if updated else "",
            "url": url,
        }
        for npi in sorted(npis)
        for issuer, wording in sorted(found.items())
    ]


def download_hospital_files(folders: dict[str, Path], workers: int = 4) -> None:
    """Write hospital_plans.csv for each state that has a list of hospital websites."""
    with SITES.open(encoding="utf-8") as handle:
        sites = [row for row in csv.DictReader(handle) if row["state"] in folders]
    for state in sorted({site["state"] for site in sites}):
        raw = folders[state]
        with (raw / "official.csv").open(encoding="utf-8", newline="") as handle:
            hospitals = {
                r["npi"] for r in csv.DictReader(handle) if r["category"] == "Hospital" and r["npi"]
            }
        websites = [site["website"] for site in sites if site["state"] == state]
        with ThreadPoolExecutor(8) as threads:
            links = list(dict.fromkeys(itertools.chain(*threads.map(find_files, websites))))
        with ProcessPoolExecutor(workers) as processes:
            rows = itertools.chain(
                *processes.map(read_hospital, [(state, url, hospitals) for url in links])
            )
            write_csv(raw / "hospital_plans.csv", list(rows), COLUMNS)


COLUMNS = ["npi", "issuer_id", "hospital_wording", "file_date", "url"]
