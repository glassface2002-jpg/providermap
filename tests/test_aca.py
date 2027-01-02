"""ACA facility database: built offline from a few made-up records."""

from __future__ import annotations

import gzip
import io
import json
import zipfile
from datetime import date
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from aca import download, hospital_files, price_files, state_exchanges  # noqa: E402
from aca.run import build, combine  # noqa: E402

PLAN = "11111AZ0010001"
HOSPITAL, CLINIC, PERSON, CLOSED = "1000000001", "1000000002", "1000000003", "1000000004"
PRICED, FAR = "1000000005", "1000000006"


def listing(npi: str, address: str, **changes) -> dict:
    record = {
        "issuer_id": "11111",
        "npi": npi,
        "facility_name": f"Facility {npi}",
        "facility_types": ["Any"],
        "last_updated_on": "2026-12-01",
        "addresses": [{"address": address, "city": "Phoenix", "state": "AZ", "zip": "85001"}],
        "plans": [{"plan_id": PLAN, "tier": "PREFERRED", "years": [2027]}],
    }
    return record | changes


def registry(npi: str, address: str, code: str, **changes) -> dict:
    entry = {
        "npi": npi,
        "is_organization": True,
        "is_active": True,
        "name": "REGISTERED NAME",
        "taxonomy_code": code,
        "places": [{"address": address, "zip": "85001"}],
    }
    return entry | changes


def build_database(
    tmp_path: Path, listings: list[dict], nppes: list[dict], state: str = "AZ", **files
):
    raw = tmp_path / "raw"
    (raw / "facilities" / "11111").mkdir(parents=True)
    texts = {
        "plans.csv": f"plan_id,issuer_id,issuer_name\n{PLAN},11111,Good Insurer\n"
        "22222AZ0010001,22222,Blocked Insurer\n",
        "issuers.csv": "issuer_id,issuer_name,index_url\n11111,Good Insurer,x\n22222,Blocked Insurer,y\n",
        "source_files.csv": "issuer_id,url,status,records,kept\n11111,a,ok,5,5\n22222,y,http 403,,\n",
        "price_plans.csv": "issuer_id,plan_id,url,last_updated_on\n",
        "price_npis.csv": "url,npi\n",
        "price_sources.csv": "issuer_id,url,status,records,kept\n",
        "official.csv": "category,ccn,npi,name,address,city,zip,phone\n"
        f"Hospital,030001,{HOSPITAL},BIG HOSPITAL,100 NORTH MAIN STREET,PHOENIX,85001,\n"
        "Dialysis,032500,,KIDNEY PLACE,7 E OAK AVE,PHOENIX,85001,\n",
        "nppes.jsonl": "\n".join(json.dumps(n) for n in nppes),
        "facilities/11111/0000.jsonl": "\n".join(json.dumps(x) for x in listings),
    }
    for name, text in (texts | files).items():
        (raw / name).write_text(text, encoding="utf-8")
    database = tmp_path / "aca.duckdb"
    build(raw, database, state, 2027, date(2026, 12, 29))
    return duckdb.connect(str(database), read_only=True)


def ratings(con) -> dict[str, tuple[str, str]]:
    rows = con.execute("SELECT npi, rating, rating_reason FROM facilities").fetchall()
    return {npi: (rating, reason) for npi, rating, reason in rows}


def test_ratings_follow_the_checks(tmp_path):
    con = build_database(
        tmp_path,
        [
            listing(HOSPITAL, "100 N. Main St, Suite 5"),
            listing(CLINIC, "200 S Elm Rd"),
            listing(PERSON, "300 Pine Rd"),
            listing(CLOSED, "400 Fir Rd"),
        ],
        [
            registry(HOSPITAL, "100 N MAIN ST", "282N00000X"),
            registry(CLINIC, "200 SOUTH ELM ROAD", "261Q00000X"),
            registry(PERSON, "300 PINE RD", "207Q00000X", is_organization=False),
            {"npi": CLOSED, "places": []},
        ],
    )
    assert ratings(con) == {
        HOSPITAL: ("High", "Passed every check"),
        CLINIC: ("Medium", "Address agrees, no official list for this type"),
        PERSON: ("Low", "NPI is not an active organization"),
        CLOSED: ("Low", "NPI is not an active organization"),
    }


def test_stale_and_wrong_address_lower_the_rating(tmp_path):
    con = build_database(
        tmp_path,
        [
            listing(HOSPITAL, "100 N Main St", last_updated_on="2026-01-01"),
            listing(CLINIC, "999 Somewhere Else Rd"),
        ],
        [
            registry(HOSPITAL, "100 N MAIN ST", "282N00000X"),
            registry(CLINIC, "200 S ELM RD", "261Q00000X"),
        ],
    )
    assert ratings(con)[HOSPITAL][0] == "Low"
    assert ratings(con)[CLINIC] == ("Low", "Address unconfirmed")


def test_dialysis_matches_the_official_list_by_address(tmp_path):
    con = build_database(
        tmp_path,
        [listing(CLINIC, "7 East Oak Avenue")],
        [registry(CLINIC, "7 E OAK AVE", "261QE0700X")],
    )
    assert ratings(con)[CLINIC][0] == "High"


def test_a_neighbor_in_the_same_office_building_is_not_a_match(tmp_path):
    con = build_database(
        tmp_path,
        [listing(CLINIC, "2929 N 44th St")],
        [registry(CLINIC, "2929 N 44TH ST", "251E00000X")],
        **{
            "official.csv": "category,ccn,npi,name,address,city,zip,phone\n"
            f"Home health,037000,{PERSON},OTHER AGENCY,2929 N 44TH ST,PHOENIX,85001,\n"
        },
    )
    assert ratings(con)[CLINIC] == ("Medium", "Address agrees, not on the official list")


def test_a_facility_listed_under_its_old_owner_is_flagged(tmp_path):
    con = build_database(
        tmp_path,
        [listing(CLINIC, "100 N Main St")],
        [registry(CLINIC, "100 N MAIN ST", "282N00000X")],
    )
    reason = "Medicare has a different NPI here, maybe a new owner"
    assert ratings(con)[CLINIC] == ("Medium", reason)
    current = con.execute("SELECT official_name_at_address FROM facilities").fetchone()
    assert current == ("BIG HOSPITAL",)


def test_spelling_variants_merge_and_nothing_disappears_silently(tmp_path):
    con = build_database(
        tmp_path,
        [
            listing(HOSPITAL, "100 N Main St"),
            listing(HOSPITAL, "100 North Main Street, Ste 2"),
            listing(CLINIC, "1 A St", plans=[{"plan_id": PLAN, "tier": "X", "years": [2026]}]),
            listing(CLINIC, "2 B St", plans=[{"plan_id": "11111AZ9990001", "years": [2027]}]),
            listing(CLINIC, "3 C St", addresses=[{"address": "3 C St", "state": "NV"}]),
        ],
        [registry(HOSPITAL, "100 N MAIN ST", "282N00000X")],
    )
    assert con.execute("SELECT count(*) FROM facilities").fetchone() == (1,)
    left_out = con.execute(
        "SELECT detail FROM quality_log WHERE step = 'Listing left out' ORDER BY 1"
    ).fetchall()
    assert [r[0] for r in left_out] == [
        "Address in another state",
        "Listed for another plan year",
        "Plan not on the CMS medical plan list",
    ]
    merged = "SELECT row_count FROM quality_log WHERE step = 'Repeated listing merged'"
    assert con.execute(merged).fetchone() == (1,)


def test_quotes_inside_an_official_address_are_read(tmp_path):
    row = f'Hospital,030001,{HOSPITAL},BIG HOSPITAL,"100 Main St ""A""",PHOENIX,85001,\n'
    con = build_database(
        tmp_path,
        [listing(HOSPITAL, "100 Main St")],
        [registry(HOSPITAL, "9 OTHER ST", "282N00000X")],
        **{"official.csv": "category,ccn,npi,name,address,city,zip,phone\n" + row},
    )
    assert ratings(con)[HOSPITAL][0] == "High"


@pytest.mark.parametrize(
    ("facilities", "status", "problem"),
    [(50, "Loaded", None), (49, "Partial", "lists very few facilities")],
)
def test_blocked_and_nearly_empty_insurers_are_flagged(tmp_path, facilities, status, problem):
    con = build_database(
        tmp_path,
        [listing(HOSPITAL, f"{n} Main St") for n in range(1, facilities + 1)],
        [registry(HOSPITAL, "1 MAIN ST", "282N00000X")],
    )
    rows = con.execute("SELECT issuer_id, status, problem, facilities FROM issuers ORDER BY 1")
    assert rows.fetchall() == [
        ("11111", status, problem, facilities),
        ("22222", "Missing", "http 403", 0),
    ]


def test_states_are_combined_only_if_every_facility_is_unique(tmp_path):
    build_database(
        tmp_path,
        [listing(HOSPITAL, "100 N Main St")],
        [registry(HOSPITAL, "100 N MAIN ST", "282N00000X")],
    ).close()
    one, everything = tmp_path / "aca.duckdb", tmp_path / "all.duckdb"
    combine({"AZ": one}, everything)
    with duckdb.connect(str(everything), read_only=True) as con:
        assert con.execute("SELECT DISTINCT state FROM issuers").fetchall() == [("AZ",)]
    with pytest.raises(RuntimeError, match="twice"):
        combine({"AZ": one, "TX": one}, everything)


def test_an_insurer_without_facilities_is_not_called_loaded(tmp_path):
    last_year = [{"plan_id": PLAN, "tier": "T", "years": [2026]}]
    con = build_database(
        tmp_path,
        [
            listing(HOSPITAL, "100 N Main St", plans=last_year),
            listing(
                CLINIC,
                "5 Elm St",
                issuer_id="22222",
                plans=[{"plan_id": "22222AZ0010001", "tier": "T", "years": [2027]}],
            ),
        ],
        [
            registry(HOSPITAL, "100 N MAIN ST", "282N00000X"),
            registry(CLINIC, "5 ELM ST", "261Q00000X"),
        ],
    )
    row = con.execute("SELECT status, problem FROM issuers WHERE issuer_id = '11111'").fetchone()
    assert row == ("Missing", "its files list no facilities for these plans")


def test_a_failed_build_keeps_the_old_database(tmp_path):
    build_database(
        tmp_path,
        [listing(HOSPITAL, "100 N Main St")],
        [registry(HOSPITAL, "100 N MAIN ST", "282N00000X")],
    ).close()
    before = (tmp_path / "aca.duckdb").read_bytes()
    (tmp_path / "raw" / "nppes.jsonl").write_text(json.dumps({"npi": "1"}))
    with pytest.raises(RuntimeError, match="never looked up"):
        build(tmp_path / "raw", tmp_path / "aca.duckdb", "AZ", 2027, date(2026, 12, 29))
    assert (tmp_path / "aca.duckdb").read_bytes() == before


@pytest.mark.parametrize("size", [1, 7, 1000])
def test_records_survive_any_chunk_size(size):
    records = [{"npi": "1", "name": "A, ] } \u00e9"}, {"plans": [{"plan_id": "x"}]}, {}]
    text = "\ufeff " + json.dumps(records, indent=1)
    chunks = [text[i : i + size] for i in range(0, len(text), size)]
    assert list(download.iter_records(chunks)) == records


@pytest.mark.parametrize("text", ['[{"a": 1}, {"b"', '[{"a": 1}', '{"error": "no"}', "<html>", ""])
def test_a_cut_off_file_is_an_error(text):
    with pytest.raises(ValueError):
        list(download.iter_records([text]))


def test_only_this_states_facilities_are_kept():
    plan = {"plan_id": PLAN, "network_tier": "T", "years": [2027]}
    other = {"plan_id": "11111TX0010001", "years": [2027]}
    facility = {"type": "Facility", "npi": 1000000001, "plans": [plan, other]}
    kept = download.facility_for_state(facility, "11111", "AZ")
    assert kept is not None
    assert kept["npi"] == HOSPITAL
    assert [p["plan_id"] for p in kept["plans"]] == [PLAN]
    assert download.facility_for_state(facility | {"type": "INDIVIDUAL"}, "11111", "AZ") is None
    assert download.facility_for_state(facility | {"plans": [other]}, "11111", "AZ") is None


def test_latest_release_is_used():
    def release(day):
        return {
            "title": f"Hospital Enrollments : {day}",
            "distribution": [{"downloadURL": f"https://x/{day}.csv"}, {"format": "API"}],
        }

    catalog = [release("2026-08-01"), release("2026-11-01"), release("2025-12-01")]
    url = download.latest_enrollment_url(catalog, "Hospital Enrollments")
    assert url == "https://x/2026-11-01.csv"


@pytest.mark.parametrize(
    ("states", "status", "kept"),
    [(["TX"], "skipped, only lists TX", 0), (["TX", "AZ"], "ok", 750), (["AZ"], "ok", 1500)],
)
def test_other_states_files_are_left_early_but_mixed_files_are_read(tmp_path, states, status, kept):
    httpx = pytest.importorskip("httpx")
    records = [
        {
            "type": "FACILITY",
            "npi": str(i),
            "plans": [{"plan_id": f"11111{states[i % len(states)]}0010001", "years": [2027]}],
        }
        for i in range(1500)
    ]
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=records))
    with httpx.Client(transport=transport) as client:
        targets = {"11111AZ": tmp_path / "AZ" / "0.jsonl"}
        log = tmp_path / "log.json"
        result = download.download_provider_file(client, "https://x", log, targets)
    assert (result["status"], result["kept"]) == (status, {"11111AZ": kept})


def test_one_file_is_read_once_and_split_by_state(tmp_path):
    httpx = pytest.importorskip("httpx")
    requests = []
    plans = [{"plan_id": p, "years": [2027]} for p in (PLAN, "33333TX0010001", "44444OH0010001")]
    records = [
        {"type": "FACILITY", "npi": HOSPITAL, "plans": plans},
        {"type": "FACILITY", "npi": CLINIC, "plans": plans[:1]},
    ]

    def answer(request):
        requests.append(request)
        return httpx.Response(200, json=records)

    targets = {"11111AZ": tmp_path / "AZ" / "0.jsonl", "33333TX": tmp_path / "TX" / "0.jsonl"}
    log = tmp_path / "log.json"
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        first = download.download_provider_file(client, "https://x", log, targets)
        again = download.download_provider_file(client, "https://x", log, targets)
        assert first == again
        assert len(requests) == 1  # a finished file is not read again
        assert first["kept"] == {"11111AZ": 2, "33333TX": 1}
        texas = json.loads(targets["33333TX"].read_text())
        assert [p["plan_id"] for p in texas["plans"]] == ["33333TX0010001"]
        download.download_provider_file(client, "https://x", log, {"11111AZ": targets["11111AZ"]})
        assert len(requests) == 2  # asking for other states reads it again


def test_insurers_take_turns():
    assert download.take_turns([1, 2, 3, 4], ["a", "a", "a", "b"]) == [1, 4, 2, 3]


def test_a_cut_off_download_leaves_no_file(tmp_path):
    httpx = pytest.importorskip("httpx")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text='[{"a": 1}'))
    with httpx.Client(transport=transport) as client:
        target = tmp_path / "0000.jsonl"
        result = download.download_provider_file(
            client, "https://x", tmp_path / "log.json", {"11111AZ": target}
        )
    assert "ended early" in result["status"]
    assert not target.exists()


def test_registry_file_is_read_for_listed_facilities_only(tmp_path):
    (tmp_path / "facilities").mkdir()
    priced = f"url,npi\nx,{PERSON}\nx,{PRICED}\nx,{FAR}\n"
    (tmp_path / "price_npis.csv").write_text(priced)
    listings = [listing(HOSPITAL, "1 A St"), listing(CLOSED, "2 B St"), listing(CLINIC, "3 C St")]
    text = "\n".join(json.dumps(x) for x in listings)
    (tmp_path / "facilities" / "0.jsonl").write_text(text, encoding="utf-8")

    columns = [
        "NPI",
        "Entity Type Code",
        "Provider Organization Name (Legal Business Name)",
        "Provider First Line Business Practice Location Address",
        "Provider Business Practice Location Address Postal Code",
        "Healthcare Provider Taxonomy Code_1",
        "Healthcare Provider Primary Taxonomy Switch_1",
        "Healthcare Provider Taxonomy Code_2",
        "Healthcare Provider Primary Taxonomy Switch_2",
        "Provider Business Practice Location Address City Name",
        "Provider Business Practice Location Address State Name",
        "Provider Business Practice Location Address Telephone Number",
    ]
    second = [
        "NPI",
        "Provider Secondary Practice Location Address- Address Line 1",
        "Provider Secondary Practice Location Address - Postal Code",
    ]

    def table(*rows):
        return "\n".join(",".join(f'"{v}"' for v in row) for row in rows) + "\n"

    archive = tmp_path / "nppes.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("npidata_pfile_1_fileheader.csv", table(columns))
        z.writestr(
            "npidata_pfile_1.csv",
            table(
                columns,
                [
                    HOSPITAL,
                    "2",
                    "BIG, HOSPITAL",
                    "1 A ST",
                    "850011234",
                    "X",
                    "N",
                    "282N00000X",
                    "Y",
                    "PHOENIX",
                    "AZ",
                    "6025550100",
                ],
                [CLOSED] + [""] * 11,
                [PERSON, "1", "", "9 Z ST", "85001", "207Q00000X", "Y", "", "", "MESA", "AZ", ""],
                [
                    PRICED,
                    "2",
                    "LAB",
                    "8 Y ST",
                    "85001",
                    "291U00000X",
                    "Y",
                    "",
                    "",
                    "MESA",
                    "AZ",
                    "",
                ],
                [FAR, "2", "LAB", "8 Y ST", "75001", "291U00000X", "Y", "", "", "DALLAS", "TX", ""],
            ),
        )
        z.writestr("pl_pfile_1.csv", table(second, [HOSPITAL, "5 E ST", "85002"]))
    download.extract_registry(archive, {"AZ": tmp_path})

    lines = (tmp_path / "nppes.jsonl").read_text(encoding="utf-8").splitlines()
    saved = {r["npi"]: r for r in map(json.loads, lines)}
    assert set(saved) == {HOSPITAL, CLOSED, CLINIC, PRICED}  # not the person, nor Texas
    assert saved[HOSPITAL]["taxonomy_code"] == "282N00000X"
    assert saved[HOSPITAL]["name"] == "BIG, HOSPITAL"
    assert [p["zip"] for p in saved[HOSPITAL]["places"]] == ["85001", "85002"]
    assert saved[CLOSED]["is_active"] is False
    assert "is_active" not in saved[CLINIC]


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("908-A W Chandler Blvd", "908 W CHANDLER BLVD # B", True),
        ("5130 N Hwy 89", "5130 N US HIGHWAY 89", True),
        ("2692 S Avenue B", "2692 S AVE B", True),
        ("1114S Higley Rd", "1114 S. Higley Road", True),
        ("N88W14275 Main St", "N88 W14275 MAIN STREET", True),
        ("W2850 State Road 28", "W2850 STATE HWY 28", True),
        ("7900NW 27th Ave", "7900 NW 27TH AVE", True),
        ("9810 FM 1960 Bypass", "9810 FARM TO MARKET RD 1960", True),
        ("2019 County Road 394", "2019 CR 394", True),
        ("9500 NC Highway 94 N", "9500 HWY 94", True),
        ("950 Saint Andrews St", "950 S ST ANDREWS ST", True),
        ("1200 US 1", "1200 US HIGHWAY 1", True),
        ("5130 N Hwy 89", "5130 N Hwy 92", False),
        ("9810 FM 1960", "9810 FM 2920", False),
        ("N88W14275 Main St", "N87W14275 Main St", False),
        ("2692 S Avenue B", "2692 S Avenue C", False),
        ("100 Main St", "102 Main St", False),
        ("PO Box 441", "PO Box 441", False),
    ],
)
def test_street_spellings(tmp_path, one, other, same):
    con = duckdb.connect()
    script = (Path(download.__file__).parent / "build.sql").read_text(encoding="utf-8")
    con.execute(script[: script.index("CREATE TABLE plans")])
    query = "SELECT coalesce(address_key(?, '85001') = address_key(?, '85001'), false)"
    assert con.execute(query, [one, other]).fetchone() == (same,)


@pytest.mark.parametrize(
    ("name", "matches"),
    [
        ("WALGREENS #11966", True),
        ("Walgreen Co", True),
        ("PHOENIX FAMILY MEDICINE", False),
        ("CVS PHARMACY", False),
    ],
)
def test_lists_without_npis_need_the_same_name(tmp_path, name, matches):
    con = build_database(
        tmp_path,
        [listing(CLINIC, "5 Elm St Ste 2", facility_name="Walgreens Phoenix Pharmacy 11966")],
        [registry(CLINIC, "5 ELM ST", "3336C0003X", name="WALGREEN ARIZONA DRUG CO")],
        **{
            "official.csv": "category,ccn,npi,name,address,city,zip,phone\n"
            f"Pharmacy,1,,{name},5 ELM STREET,PHOENIX,85001,\n"
        },
    )
    assert ratings(con)[CLINIC][0] == ("High" if matches else "Medium")


def test_a_lab_inside_a_pharmacy_is_not_the_pharmacys_lab(tmp_path):
    lab = "LABORATORY CORPORATION OF AMERICA HOLDINGS"
    con = build_database(
        tmp_path,
        [
            listing(CLINIC, "5 Elm St", facility_name="Labcorp at Walgreens"),
            listing(HOSPITAL, "9 Oak St", facility_name="Labcorp at Walgreens"),
        ],
        [
            registry(CLINIC, "5 ELM ST", "291U00000X", name=lab),
            registry(HOSPITAL, "9 OAK ST", "291U00000X", name=lab),
        ],
        **{
            "official.csv": "category,ccn,npi,name,address,city,zip,phone\n"
            "Laboratory,1,,WALGREENS #03159,5 ELM STREET,PHOENIX,85001,\n"
            "Laboratory,2,,LABCORP PHOENIX,9 OAK STREET,PHOENIX,85001,\n"
        },
    )
    assert ratings(con)[CLINIC][0] == "Medium"
    assert ratings(con)[HOSPITAL][0] == "High"


def test_price_files_fill_gaps_but_never_earn_high(tmp_path):
    con = build_database(
        tmp_path,
        [listing(CLINIC, "5 Elm St", facility_name="Directory name")],
        [
            registry(HOSPITAL, "100 N MAIN ST", "282N00000X", city="PHOENIX", state="AZ"),
            registry(CLINIC, "5 ELM ST", "261Q00000X", city="PHOENIX", state="AZ"),
            registry(PRICED, "9 OAK ST", "291U00000X", city="PHOENIX", state="AZ"),
        ],
        **{
            "price_plans.csv": "issuer_id,plan_id,url,last_updated_on\n"
            "22222,22222AZ0010001,x,2026-12-01\n",
            "price_npis.csv": f"url,npi\nx,{HOSPITAL}\nx,{CLINIC}\nx,{PRICED}\nx,{PERSON}\n",
        },
    )
    assert ratings(con) == {
        HOSPITAL: ("Medium", "Only in a price file, but on an official list"),
        CLINIC: ("Medium", "Address agrees, no official list for this type"),
        PRICED: ("Low", "Only in a price file, which gives no location"),
    }
    row = "SELECT facility_name, insurers_listing FROM facilities WHERE npi = ?"
    assert con.execute(row, [CLINIC]).fetchone() == ("Directory name", 2)
    status = "SELECT status, facilities FROM issuers WHERE issuer_id = '22222'"
    assert con.execute(status).fetchone() == ("Partial", 3)  # too few to trust
    sources = "SELECT DISTINCT source FROM facility_plans WHERE issuer_id = '22222'"
    assert con.execute(sources).fetchall() == [("Price file",)]


@pytest.mark.parametrize("size", [1, 50, 10_000])
def test_price_file_is_read_up_to_the_prices(size):
    start = b'{"last_updated_on": "2026-12-01", "provider_references": [{"npi": [1000000001,'
    parts = [start, b'"1000000002"]}], "in_network": [{"npi": [1999999999]}']
    packed = b"".join(gzip.compress(p) for p in parts)  # real files come in several gzip parts
    chunks = [packed[i : i + size] for i in range(0, len(packed), size)]
    found = price_files.read_providers(price_files.unzip(chunks))
    assert found == ({HOSPITAL, CLINIC}, "2026-12-01")


@pytest.mark.parametrize("text", [b"", b"{}", b'{"npi": [1000000001]}', b'{"in_network": []}'])
def test_an_unfinished_price_file_is_an_error(text):
    with pytest.raises(ValueError):
        price_files.read_providers([text])


def zipped(text: bytes) -> bytes:
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("rates.json", text)
    return body.getvalue()


@pytest.mark.parametrize("pack", [bytes, gzip.compress, zipped])
@pytest.mark.parametrize("size", [7, 5_000_000])
def test_price_files_are_unpacked_whatever_the_format(pack, size):
    text = b'{"x": "' + b"y" * 5000 + b'"}'
    body = pack(text)
    chunks = (body[i : i + size] for i in range(0, len(body), size))
    assert b"".join(price_files.unpack(chunks)) == text


def test_a_very_long_provider_list_is_kept_whole():
    npis = [str(1_000_000_000 + n) for n in range(30_000)]
    text = f'{{"provider_references":[{{"npi":[{",".join(npis)}]}}],"in_network":['.encode()
    chunks = [text[i : i + 1000] for i in range(0, len(text), 1000)]
    assert price_files.read_providers(chunks)[0] == set(npis)


@pytest.mark.parametrize("size", [1, 40, 10_000])
def test_only_individual_plans_are_kept_from_a_huge_index(size):
    def group(plan: str, market: str) -> dict:
        plans = [{"plan_id": plan, "plan_market_type": market}]
        return {"reporting_plans": plans, "in_network_files": [{"location": f"{plan}.json"}]}

    groups = [group("1", "group"), group("2", "individual"), group("3", "individual")]
    text = json.dumps({"version": "2", "reporting_structure": groups}, separators=(",", ":"))
    chunks = [text.encode()[i : i + size] for i in range(0, len(text), size)]
    assert [json.loads(g) for g in price_files.index_groups(chunks)] == groups[1:]
    with pytest.raises(ValueError):
        list(price_files.index_groups([text.encode()[:-20]]))


def test_a_directory_left_from_an_old_year_counts_as_blocked(tmp_path):
    (tmp_path / "plans.csv").write_text("plan_id,issuer_id\na,11111\nb,22222\n", encoding="utf-8")
    for issuer, year in (("11111", 2027), ("22222", 2023)):
        folder = tmp_path / "facilities" / issuer
        folder.mkdir(parents=True)
        plans = [{"plan_id": "x", "years": [year]}]
        (folder / "0.jsonl").write_text(json.dumps({"plans": plans}), encoding="utf-8")
    blocked = price_files.blocked_plans(tmp_path, {2026, 2027})
    assert [plan["issuer_id"] for plan in blocked] == ["22222"]


def test_last_years_listings_count_only_where_the_plan_list_is_last_years(tmp_path):
    def years(state: str) -> list:
        plan = PLAN.replace("AZ", state)
        where = [{"address": "5 Elm St", "city": "Denver", "state": state, "zip": "80201"}]
        con = build_database(
            tmp_path / state,
            [
                listing(n, "", addresses=where, plans=[{"plan_id": plan, "years": y}])
                for n, y in ((CLINIC, [2026, 2027]), (HOSPITAL, [2026]), (PERSON, [2025]))
            ],
            [registry(n, "5 ELM ST", "261Q00000X") for n in (CLINIC, HOSPITAL, PERSON)],
            state=state,
            **{"plans.csv": f"plan_id,issuer_id,issuer_name\n{plan},11111,Good Insurer\n"},
        )
        return con.execute(
            "SELECT npi, plan_year FROM facility_plans JOIN facilities USING (facility_id) ORDER BY 1"
        ).fetchall()

    assert years("CO") == [(HOSPITAL, 2026), (CLINIC, 2027)]
    assert years("AZ") == [(CLINIC, 2027)]


def test_every_state_insurer_is_named_once():
    insurers = state_exchanges.insurers()
    assert len({i["issuer_id"] for i in insurers}) == len(insurers)
    assert {i["state"] for i in insurers} == set(state_exchanges.PUF_NAMES)
    assert all(i["issuer_name"] for i in insurers)


@pytest.mark.parametrize("size", [3, 90, 10_000])
def test_only_the_marketplace_network_is_read_from_a_shared_file(size):
    entries = [
        {"provider_group_id": 1, "network_name": ["PPO"], "provider_groups": [{"npi": [int(FAR)]}]},
        {
            "provider_group_id": 2,
            "network_name": ["PPO", "PATHWAY X"],
            "provider_groups": [{"npi": [int(CLINIC)]}, {"npi": [int(HOSPITAL)]}],
        },
    ]
    text = json.dumps({"provider_references": entries, "in_network": []}).encode()
    chunks = [text[i : i + size] for i in range(0, len(text), size)]
    found, _ = price_files.read_networks(chunks, {"PATHWAY X"})
    assert found == {"PATHWAY X": {CLINIC, HOSPITAL}}
    with pytest.raises(ValueError):
        price_files.read_networks(chunks, {"PATHWAY"})


def test_rented_travel_networks_are_ignored():
    own, travel = (
        "https://x/own_in-network-rates.json",
        "https://y/2026-12_131_17B0_rates.json.gz?k=1",
    )
    plans = [{"plan_id": PLAN, "plan_market_type": "individual"}]
    group = {
        "reporting_plans": plans,
        "in_network_files": [{"location": own}, {"location": travel}],
    }
    assert price_files.network_files({"reporting_structure": [group]}) == {PLAN: {own}}


def test_an_address_without_letters_or_digits_is_left_out(tmp_path):
    nppes = [
        registry(HOSPITAL, "100 N MAIN ST", "282N00000X"),
        registry(CLINIC, "2 ELM ST", "261Q00000X"),
    ]
    con = build_database(
        tmp_path, [listing(HOSPITAL, "100 N Main St"), listing(CLINIC, ".")], nppes
    )
    assert list(ratings(con)) == [HOSPITAL]
    left_out = "SELECT detail FROM quality_log WHERE step = 'Listing left out'"
    assert ("No street address",) in con.execute(left_out).fetchall()


@pytest.mark.parametrize(
    "file, issuer, network, wanted",
    [
        ("NV_CNGAMED0000", "60156", "NVN001", "NV HMO PATHWAY X GK ON-EXCH"),
        ("NV_CNGAMED0000", "60156", "NVN003", None),  # not known which providers, so not used
        ("nw_rates", "23371", "WAN001", "KPNW NETWORK"),
        ("ga_rates", "89942", "GAN003", ""),
    ],
)
def test_which_network_is_read(file, issuer, network, wanted):
    plan = {"issuer_id": issuer, "network_id": network}
    assert price_files.network_name(f"https://x/{file}.json.gz?sig=1", plan) == wanted


TALL = """hospital_name,last_updated_on,type_2_npi
Big Hospital,2026-09-01,1000000001
description,payer_name,plan_name,standard_charge|negotiated_dollar,notes
"Visit, long",Blue Plan,Exchange,120.50,"two
lines"
Visit,Oscar,Exchange,,no price
Visit,Blue Plan,PPO,99,
"""
WIDE = """hospital_name,last_updated_on
Big Hospital,2026-09-01
description,standard_charge|gross,standard_charge|Blue Plan|Exchange|negotiated_dollar,standard_charge|Oscar|Exchange|negotiated_dollar,standard_charge|Blue Plan|PPO|negotiated_percentage
Visit,200,,,50
Visit,200,120.50,,50
"""
JSON = """{"hospital_name": "Big Hospital", "standard_charge_information": [{"payers_information": [
{"payer_name": "Blue Plan", "plan_name": "Exchange", "standard_charge_dollar": 120.5},
{"plan_name": "PPO", "payer_name": "Blue Plan", "standard_charge_dollar": 99}]}]}"""


@pytest.mark.parametrize("size", [70, 100_000])
@pytest.mark.parametrize("text", [TALL, WIDE, JSON])
def test_hospital_files_in_every_layout(text, size):
    chunks = [text[i : i + size] for i in range(0, len(text), size)]
    found = set(hospital_files.read_plans(chunks))
    assert found == {("Blue Plan", "Exchange"), ("Blue Plan", "PPO")}


@pytest.mark.parametrize(
    "payer, plan, issuer",
    [
        ("BCBS", "Focus Exchange", "53901"),
        ("Blue Cross Blue Shield of Arizona", "BXBSAZ Neighborhood", "53901"),
        ("Health Choice Arizona, Inc.", "ACA Health Plan", "53901"),
        ("UHC HIX", "UHC HIX", "40702"),
        ("Ambetter Marketplace", "Ambetter Marketplace", "91450"),
        ("Health Choice Arizona", "AHCCCS", None),  # Medicaid
        ("Ambetter", "Medicare Advantage", None),
        ("BCBS", "All Commercial Plans", None),
        ("Oscar Health Plan", "Commercial", None),
        ("AETNA EXCHANGE", "AETZ", None),  # does not sell here
    ],
)
def test_only_clear_marketplace_wording_counts(payer, plan, issuer):
    assert hospital_files.marketplace_insurer("AZ", payer, plan) == issuer


def test_hospital_index_links():
    text = (
        "location-name: A\nmrf-url: https://x/a.csv\n\nlocation-name: B\nMRF-URL: https://x/a.csv\n"
    )
    assert hospital_files.file_links(text) == ["https://x/a.csv"]


def test_evidence_for_the_marketplace_plan(tmp_path):
    con = build_database(
        tmp_path,
        [
            listing(HOSPITAL, "100 N Main St"),
            listing(HOSPITAL, "77 Therapy Rd"),
            listing(CLINIC, "200 S Elm Rd"),
        ],
        [
            registry(HOSPITAL, "100 N MAIN ST", "282N00000X"),
            registry(CLINIC, "200 S ELM RD", "261Q00000X"),
            registry(PRICED, "5 OAK ST", "282N00000X", state="AZ", city="PHOENIX"),
        ],
        **{
            "price_plans.csv": "issuer_id,plan_id,url,last_updated_on\n"
            "22222,22222AZ0010001,p,2026-12-01\n",
            "price_npis.csv": f"url,npi\np,{PRICED}\n",
            "hospital_plans.csv": "npi,issuer_id,hospital_wording,file_date,url\n"
            f"{HOSPITAL},11111,Good | Exchange,2026-09-01,h\n"
            f"{CLINIC},22222,Blocked | Exchange,2026-09-01,h\n"  # not the insurer that lists it
            f"{PRICED},22222,Blocked | Exchange,2026-09-01,h\n",
        },
    )
    rows = con.execute("SELECT npi, address, aca_evidence FROM facilities").fetchall()
    assert {(npi, address[:3]): evidence for npi, address, evidence in rows} == {
        (HOSPITAL, "100"): "Confirmed by both sides",
        (HOSPITAL, "77 "): "Listed by the insurer",
        (CLINIC, "200"): "Listed by the insurer",
        (PRICED, "5 O"): "Contract only",
    }


@pytest.mark.parametrize("name", ["BANK OF AMERICA", "PRIMARY/CORRESPONDENCE/REMIT", " "])
def test_a_payment_name_is_replaced_by_the_registered_name(tmp_path, name):
    con = build_database(
        tmp_path,
        [listing(CLINIC, "200 S Elm Rd", facility_name=name)],
        [registry(CLINIC, "200 S ELM RD", "261Q00000X")],
    )
    assert con.execute("SELECT facility_name FROM facilities").fetchall() == [("REGISTERED NAME",)]


@pytest.mark.parametrize("address", ["PO Box 12", "P.O. BOX 12", "Post Office Box 12"])
def test_a_po_box_is_not_a_confirmed_address(tmp_path, address):
    con = build_database(
        tmp_path, [listing(HOSPITAL, address)], [registry(HOSPITAL, "PO BOX 12", "282N00000X")]
    )
    assert ratings(con)[HOSPITAL] == ("Medium", "On an official list, address is a PO box")


def chain(tmp_path, listings: list[dict], *extra: dict) -> dict:
    """Two dialysis centers of one company, and what each listing is rated."""
    con = build_database(
        tmp_path,
        listings,
        [
            registry(CLINIC, "7 E OAK AVE", "261QE0700X", name="DESERT KIDNEY LLC"),
            registry(HOSPITAL, "9 W PINE RD", "261QE0700X", name="DESERT KIDNEY LLC"),
            *extra,
        ],
        **{
            "official.csv": "category,ccn,npi,name,address,city,zip,phone\n"
            "Dialysis,032500,,DESERT KIDNEY OAK,7 E OAK AVE,PHOENIX,85001,\n"
            "Dialysis,032501,,DESERT KIDNEY PINE,9 W PINE RD,PHOENIX,85001,\n"
        },
    )
    rows = con.execute("SELECT npi, address, rating, rating_reason FROM facilities").fetchall()
    return {(npi, address): (rating, reason) for npi, address, rating, reason in rows}


OAK, PINE = "7 E Oak Ave", "9 W Pine Rd"
PASSED = ("High", "Passed every check")
ELSEWHERE = ("High", "Passed every check, but the NPI is registered at another address")


def test_a_chain_listed_at_every_address_keeps_only_its_own(tmp_path):
    sister = ("Medium", "NPI belongs to another location of the same company")
    assert chain(
        tmp_path, [listing(npi, place) for npi in (CLINIC, HOSPITAL) for place in (OAK, PINE)]
    ) == {
        (CLINIC, OAK): PASSED,
        (CLINIC, PINE): sister,
        (HOSPITAL, OAK): sister,
        (HOSPITAL, PINE): PASSED,
    }


def test_one_npi_for_every_location_stays_high(tmp_path):
    found = chain(tmp_path, [listing(CLINIC, OAK), listing(CLINIC, PINE)])
    assert found == {(CLINIC, OAK): PASSED, (CLINIC, PINE): ELSEWHERE}


def test_an_outdated_listing_does_not_replace_the_current_one(tmp_path):
    old = listing(HOSPITAL, PINE, last_updated_on="2026-01-01")
    found = chain(tmp_path, [listing(CLINIC, OAK), listing(CLINIC, PINE), old])
    assert found[CLINIC, PINE] == ELSEWHERE


def test_an_npi_listed_only_here_may_have_moved(tmp_path):
    found = chain(tmp_path, [listing(HOSPITAL, PINE), listing(CLINIC, PINE)])
    assert found[CLINIC, PINE] == ELSEWHERE


def test_another_company_at_the_address_is_not_a_sister_location(tmp_path):
    other = registry(PRICED, "9 W PINE RD", "261QE0700X", name="VALLEY RENAL LLC")
    found = chain(
        tmp_path,
        [
            listing(CLINIC, OAK, facility_name="Desert Kidney"),
            listing(CLINIC, PINE, facility_name="Desert Kidney"),
            listing(PRICED, PINE, facility_name="Valley Renal"),
        ],
        other,
    )
    assert found[CLINIC, PINE] == ELSEWHERE


def phones(tmp_path, insurers: dict[str, str], medicare: str, registered: str, filler: int = 0):
    """The phone chosen for the hospital when these sources each give a number."""
    names = {"11111": "Good Insurer", "22222": "Blocked Insurer", "33333": "Third Insurer"}

    def record(issuer: str, phone: str, address: str, npi: str = HOSPITAL) -> dict:
        place = {"address": address, "city": "Phoenix", "state": "AZ", "zip": "85001"}
        plans = [{"plan_id": f"{issuer}AZ0010001", "tier": "PREFERRED", "years": [2027]}]
        return listing(
            npi, address, issuer_id=issuer, addresses=[place | {"phone": phone}], plans=plans
        )

    listings = [record(issuer, phone, "100 N Main St") for issuer, phone in insurers.items()]
    # The first insurer gives the same number for other places too.
    first = next(iter(insurers.values()), "")
    listings += [record("11111", first, f"{n} Oak Ave", CLINIC) for n in range(1, filler + 1)]
    con = build_database(
        tmp_path,
        listings,
        [
            registry(HOSPITAL, "100 N MAIN ST", "282N00000X", phone=registered),
            registry(CLINIC, "9 PINE ST", "261Q00000X"),
        ],
        **{
            "plans.csv": "plan_id,issuer_id,issuer_name\n"
            + "".join(f"{i}AZ0010001,{i},{name}\n" for i, name in names.items()),
            "official.csv": "category,ccn,npi,name,address,city,zip,phone\n"
            f"Hospital,030001,{HOSPITAL},BIG HOSPITAL,100 N MAIN ST,PHOENIX,85001,{medicare}\n",
        },
    )
    return con.execute(
        "SELECT phone, other_phone, phone_check FROM facilities WHERE npi = ?", [HOSPITAL]
    ).fetchone()


A, B, C, TOLL_FREE = "6025550101", "6025550102", "6025550103", "8005550100"


@pytest.mark.parametrize(
    ("insurers", "medicare", "registered", "expected"),
    [
        ([A], "(602) 555-0101", "", (A, None, "Confirmed")),
        ([A], B, B, (B, A, "Confirmed")),
        ([A, B], B, A, (B, None, "Confirmed")),  # in a tie, Medicare beats the registry
        ([A, A], B, "", (A, B, "Insurers agree")),
        ([A], B, "", (A, B, "Sources disagree")),
        ([A], "", C, (A, C, "Sources disagree")),
        ([A], "", "", (A, None, "One source")),
        ([TOLL_FREE, TOLL_FREE], B, "", (B, TOLL_FREE, "Official list only")),
        ([TOLL_FREE], "", "", (TOLL_FREE, None, "One source")),
        ([""], B, "", (B, None, "Official list only")),
        (["1-602-555-0101"], "", "", (A, None, "One source")),
        (["999-999-9999"], "", "555", (None, None, "No phone")),
    ],
)
def test_phone_is_chosen_by_votes(tmp_path, insurers, medicare, registered, expected):
    given = dict(zip(["11111", "22222", "33333"], insurers, strict=False))
    assert phones(tmp_path, given, medicare, registered) == expected


def test_one_insurer_with_two_numbers_uses_the_one_it_lists_most(tmp_path):
    def record(phone: str) -> dict:
        place = {"address": "100 N Main St", "city": "Phoenix", "state": "AZ", "zip": "85001"}
        return listing(HOSPITAL, "100 N Main St", addresses=[place | {"phone": phone}])

    con = build_database(
        tmp_path,
        [record(A), record(B), record(B)],
        [registry(HOSPITAL, "9 OTHER ST", "282N00000X")],
    )
    assert con.execute("SELECT phone FROM facilities").fetchone() == (B,)


def test_a_number_used_at_many_addresses_loses_to_the_official_one(tmp_path):
    assert phones(tmp_path, {"11111": A}, B, "", filler=4) == (B, A, "Official list only")


def test_a_number_used_at_a_few_addresses_still_counts(tmp_path):
    assert phones(tmp_path, {"11111": A}, B, "", filler=3) == (A, B, "Sources disagree")
