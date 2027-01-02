-- Builds the ACA database from the downloaded files.
-- run.py sets three variables first: raw (folder), state and plan_year, plus as_of (download date).

-- ---------------------------------------------------------------- helpers

CREATE MACRO clean_text(t) AS
    nullif(trim(regexp_replace(upper(t), '[^A-Z0-9]+', ' ', 'g')), '');

-- The house number without letters: "908-A W Elm" is 908, "7900NW 27th" is 7900 NW 27th, and
-- Wisconsin's grid number "N88 W14275 Main" is 8814275.
CREATE MACRO plain_number(address) AS
    regexp_replace(regexp_replace(regexp_replace(
        trim(upper(address)),
        '^[NSEW] ?([0-9]+) ?[NSEW] ?([0-9]+)', '\1\2'),
        '^[NSEW] ?([0-9]{3,})', '\1'),
        '^([0-9]+)(?:(NE|NW|SE|SW)|-?[A-Z]\b)', '\1 \2 ');

-- One spelling for each kind of road: highways and state roads, county roads, farm roads.
CREATE MACRO plain_street(address) AS
    regexp_replace(regexp_replace(regexp_replace(regexp_replace(regexp_replace(
        clean_text(plain_number(address)),
        '\b(?:STATE (?:ROAD|RD)|SR|(?:(?:US|STATE|[A-Z]{2}) )*(?:HWY|HIGHWAY|ROUTE|RTE|RT)(?: US)?|US)\b( [0-9]+)', 'HWY\1'),
        '\b(?:COUNTY (?:ROAD|RD)|CO RD|CR)\b', 'CR'),
        '\b(?:FARM TO MARKET|FM)(?: ROAD| RD)?\b', 'FM'),
        '\bAVENUE\b', 'AVE'),
        '\bSAINT\b', 'ST');

-- "1400 S. Dobson Rd, Ste 2" and "1400 South Dobson Road" both become "1400 DOBSON".
CREATE MACRO street_key(address) AS
    nullif(regexp_replace(
        regexp_extract(
            plain_street(address),
            '^[0-9]+ (?:(?:N|S|E|W|NE|NW|SE|SW|NORTH|SOUTH|EAST|WEST) )?(?:(?:HWY|CR|FM) [0-9]+|AVE [A-Z]\b|[A-Z0-9]+)'
        ),
        ' (N|S|E|W|NE|NW|SE|SW|NORTH|SOUTH|EAST|WEST) ', ' '
    ), '');

CREATE MACRO address_key(address, zip) AS
    street_key(address) || ' ' || left(zip, 5);

-- The telling words of a name, shortened: "WALGREENS #11966" becomes [WALGR, 11966]. Words
-- that many facilities share, and the city, say nothing about who it is.
CREATE MACRO name_words(name, city) AS
    list_transform(
        list_filter(
            string_split(
                regexp_replace(
                    replace(
                        clean_text(replace(name, '''', '')),
                        'LABORATORY CORPORATION OF AMERICA', 'LABCORP'
                    ),
                    ' AT .*$', ''  -- "Labcorp at Walgreens" is Labcorp
                ), ' '
            ),
            lambda w: length(w) >= 3
                AND NOT list_contains(string_split(coalesce(clean_text(city), ''), ' '), w)
                AND NOT regexp_full_match(w, 'THE|AND|FOR|INC|LLC|PLLC|LLP|LTD|CORP|CORPORATION|COMPANY|HEALTH|HEALTHCARE|MEDICAL|MEDICINE|CENTERS?|CTR|CLINICS?|CLINICAL|CARE|SERVICES?|HOSPITALS?|PHARMACY|PHARMACIES|DRUGS?|STORES?|LABS?|LABORATORY|LABORATORIES|COMMUNITY|FAMILY|SUPPLY|SUPPLIES|HOME|GROUP|ASSOCIATES|EQUIPMENT|DME|REGIONAL|COUNTY|STATE|DIAGNOSTICS?|PHYSICIANS?|DOCTORS?|SPECIALISTS?|DENTAL|VISION|EYE|SYSTEMS?|SOLUTIONS?|HOLDINGS?|ADVANCED?|PREMIER|UNIVERSITY|REHAB|CITY|MART|AMERICA|AMERICAN|NATIONAL|UNITED|NORTH|SOUTH|EAST|WEST|SAINT|NORTHERN|SOUTHERN|EASTERN|WESTERN|CENTRAL|ALABAMA|ALASKA|ARIZONA|ARKANSAS|CAROLINA|DAKOTA|DELAWARE|FLORIDA|HAMPSHIRE|HAWAII|INDIANA|IOWA|KANSAS|LOUISIANA|MICHIGAN|MISSISSIPPI|MISSOURI|MONTANA|NEBRASKA|OHIO|OKLAHOMA|TENNESSEE|TEXAS|UTAH|VIRGINIA|WISCONSIN|WYOMING|NEW|COLORADO|COLUMBIA|GEORGIA|IDAHO|ILLINOIS|JERSEY|KENTUCKY|MAINE|MARYLAND|NEVADA|PENNSYLVANIA|WASHINGTON')
        ),
        lambda w: left(w, 5)
    );

CREATE MACRO is_po_box(address) AS
    regexp_matches(upper(address), '^\W*(P\W*O\W*(BOX|DRAWER)|POST OFFICE BOX)\b');

-- Ten digits, without the leading 1. Made-up numbers like 999-999-9999 become blank.
CREATE MACRO clean_phone(phone) AS
    nullif(nullif(regexp_extract(
        regexp_replace(phone, '[^0-9]', '', 'g'), '^1?([2-9][0-9]{9})$', 1
    ), ''), '9999999999');

CREATE MACRO is_toll_free(phone) AS left(phone, 3) IN ('800', '833', '844', '855', '866', '877', '888');

-- ---------------------------------------------------------------- source tables

CREATE TABLE plans AS
SELECT *
FROM read_csv(getvariable('raw') || '/plans.csv', all_varchar = true, quote = '"', escape = '"');

CREATE TABLE source_files AS
SELECT
    issuer_id,
    url,
    status,
    records::BIGINT AS records_read,
    kept::BIGINT AS facilities_kept
FROM read_csv([getvariable('raw') || '/source_files.csv', getvariable('raw') || '/price_sources.csv'], all_varchar = true, quote = '"', escape = '"');

CREATE TABLE official_facilities AS
SELECT *, address_key(address, zip) AS address_key
FROM read_csv(getvariable('raw') || '/official.csv', all_varchar = true, quote = '"', escape = '"');

-- Marketplace plans that hospitals name in their own price files.
CREATE TABLE hospital_plans AS
SELECT *
FROM read_csv(getvariable('raw') || '/hospital_plans.csv', all_varchar = true, header = true, quote = '"', escape = '"');

CREATE TABLE nppes AS
SELECT *
FROM read_json(
    getvariable('raw') || '/nppes.jsonl',
    format = 'newline_delimited',
    columns = {
        npi: 'VARCHAR', is_active: 'BOOLEAN', is_organization: 'BOOLEAN', name: 'VARCHAR',
        taxonomy_code: 'VARCHAR', city: 'VARCHAR', state: 'VARCHAR', phone: 'VARCHAR',
        places: 'STRUCT(address VARCHAR, zip VARCHAR)[]'
    }
);

-- One row per insurer record, address and plan, exactly as the insurer published it.
CREATE TEMP TABLE listings AS
WITH records AS (
    SELECT *
    FROM read_json(
        getvariable('raw') || '/facilities/*/*.jsonl',
        format = 'newline_delimited',
        maximum_object_size = 100000000,
        columns = {
            issuer_id: 'VARCHAR', npi: 'VARCHAR', facility_name: 'VARCHAR',
            facility_types: 'VARCHAR[]', last_updated_on: 'VARCHAR',
            addresses: 'STRUCT(address VARCHAR, address_2 VARCHAR, city VARCHAR, state VARCHAR, zip VARCHAR, phone VARCHAR)[]',
            plans: 'STRUCT(plan_id VARCHAR, tier VARCHAR, years INTEGER[])[]'
        }
    )
),
by_address AS (
    SELECT * EXCLUDE (addresses), unnest(addresses) AS a FROM records
),
by_plan AS (
    SELECT * EXCLUDE (plans), unnest(plans) AS p FROM by_address
)
SELECT
    'Directory' AS source,
    issuer_id,
    npi,
    -- Some insurers publish an apostrophe as the text \u0027.
    nullif(trim(replace(replace(facility_name, '\u0027', ''''), '\u0026', '&')), '') AS facility_name,
    array_to_string(facility_types, ', ') AS insurer_type,
    try_cast(left(last_updated_on, 10) AS DATE) AS last_updated,
    trim(a.address) AS address,
    trim(a.city) AS city,
    upper(trim(a.state)) AS state,
    left(trim(a.zip), 5) AS zip,
    a.phone AS phone,
    p.plan_id AS plan_id,
    p.tier AS tier,
    -- Where only last year's plan list exists, a plan listed for that year counts too.
    CASE
        WHEN list_contains(p.years, getvariable('plan_year')) THEN getvariable('plan_year')
        WHEN list_contains(p.years, getvariable('plan_list_year')) THEN getvariable('plan_list_year')
    END AS plan_year
FROM by_plan
UNION ALL
-- A price file gives only an NPI, so the name and address are the registry's.
SELECT
    'Price file',
    p.issuer_id,
    n.npi,
    n.name,
    NULL,
    try_cast(p.last_updated_on AS DATE),
    n.places[1].address,
    n.city,
    n.state,
    n.places[1].zip,
    n.phone,
    p.plan_id,
    NULL,
    NULL  -- price files do not say
FROM read_csv(getvariable('raw') || '/price_plans.csv', all_varchar = true, header = true) p
JOIN read_csv(getvariable('raw') || '/price_npis.csv', all_varchar = true, header = true) x USING (url)
JOIN nppes n ON n.npi = x.npi
WHERE n.is_active AND n.is_organization AND n.state = getvariable('state');

-- ---------------------------------------------------------------- filter and merge

-- Why each listing was kept or left out. The first reason that applies wins.
CREATE TEMP TABLE sorted_listings AS
SELECT
    l.*,
    CASE
        WHEN l.state IS DISTINCT FROM getvariable('state') THEN 'Address in another state'
        WHEN l.plan_year IS NULL AND l.source = 'Directory' THEN 'Listed for another plan year'
        WHEN p.plan_id IS NULL THEN 'Plan not on the CMS medical plan list'
        WHEN clean_text(l.address) IS NULL THEN 'No street address'
        ELSE 'Kept'
    END AS outcome,
    -- Same NPI at the same street address is one facility, however it is spelled.
    md5(l.state || '|' || l.npi || '|' || coalesce(address_key(l.address, l.zip), concat_ws(' ', clean_text(l.address), l.zip)))[:12]
        AS facility_id
FROM listings l
LEFT JOIN plans p USING (plan_id);

-- Where a directory and a price file list the same facility, the directory's details win.
CREATE TEMP TABLE facility_base AS
SELECT
    facility_id,
    bool_or(source = 'Directory') AS in_directory,
    any_value(npi) AS npi,
    -- A few names are where payments go, not the facility: Walmart as BANK OF AMERICA.
    mode(facility_name) FILTER (NOT regexp_matches(upper(facility_name), '^BANK OF AMERICA|/REMIT$'))
        AS facility_name,
    mode(address) AS address,
    mode(city) AS city,
    any_value(state) AS state,
    any_value(zip) AS zip,
    mode(insurer_type) AS insurer_type,
    address_key(mode(address), any_value(zip)) AS address_key,
    any_value(insurers_listing) AS insurers_listing,
    max(last_updated) AS last_updated
FROM sorted_listings
JOIN (
    SELECT
        facility_id,
        bool_or(source = 'Directory') AS has_directory,
        count(DISTINCT issuer_id) AS insurers_listing
    FROM sorted_listings
    WHERE outcome = 'Kept'
    GROUP BY facility_id
) USING (facility_id)
WHERE outcome = 'Kept' AND (source = 'Directory' OR NOT has_directory)
GROUP BY facility_id;

-- Every phone number the insurers give for a facility, and how many insurers give it.
CREATE TEMP TABLE insurer_phones AS
SELECT
    facility_id,
    clean_phone(l.phone) AS phone,
    count(DISTINCT p.issuer_name) AS insurers,
    count(*) AS listings
FROM sorted_listings l
JOIN plans p USING (plan_id)
WHERE outcome = 'Kept' AND source = 'Directory' AND clean_phone(l.phone) IS NOT NULL
GROUP BY ALL;

CREATE TABLE facility_plans AS
SELECT
    facility_id,
    plan_id,
    any_value(issuer_id) AS issuer_id,
    min(source) AS source,
    max(plan_year) AS plan_year,
    string_agg(DISTINCT tier, ', ' ORDER BY tier) AS tier,
    max(last_updated) AS last_updated
FROM sorted_listings
WHERE outcome = 'Kept'
GROUP BY facility_id, plan_id;
