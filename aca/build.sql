-- Builds the ACA database from the downloaded files.
-- run.py sets three variables first: raw (folder), state and plan_year, plus as_of (download date).

-- ---------------------------------------------------------------- helpers

CREATE MACRO clean_text(t) AS
    nullif(trim(regexp_replace(upper(t), '[^A-Z0-9]+', ' ', 'g')), '');

-- Same street, one spelling: "908-A W ..." is number 908, and every kind of highway is HWY.
CREATE MACRO plain_street(address) AS
    regexp_replace(
        regexp_replace(
            clean_text(regexp_replace(upper(address), '^\s*([0-9]+)-?[A-Z]\b', '\1')),
            '\b(US |STATE |AZ )*(HWY|HIGHWAY|ROUTE|RTE|RT)( US)?\b', 'HWY'
        ),
        '\bAVENUE\b', 'AVE'
    );

-- "1400 S. Dobson Rd, Ste 2" and "1400 South Dobson Road" both become "1400 DOBSON".
CREATE MACRO street_key(address) AS
    nullif(regexp_replace(
        regexp_extract(
            plain_street(address),
            '^[0-9]+ (?:(?:N|S|E|W|NE|NW|SE|SW|NORTH|SOUTH|EAST|WEST) )?(?:HWY [0-9]+|AVE [A-Z]\b|[A-Z0-9]+)'
        ),
        ' (N|S|E|W|NE|NW|SE|SW|NORTH|SOUTH|EAST|WEST) ', ' '
    ), '');

CREATE MACRO address_key(address, zip) AS
    street_key(address) || ' ' || left(zip, 5);

-- ---------------------------------------------------------------- source tables

CREATE TABLE plans AS
SELECT *
FROM read_csv(getvariable('raw') || '/plans.csv', all_varchar = true);

CREATE TABLE source_files AS
SELECT
    issuer_id,
    url,
    status,
    records::BIGINT AS records_read,
    kept::BIGINT AS facilities_kept
FROM read_csv(getvariable('raw') || '/source_files.csv', all_varchar = true);

CREATE TABLE official_facilities AS
SELECT *, address_key(address, zip) AS address_key
FROM read_csv(getvariable('raw') || '/official.csv', all_varchar = true);

CREATE TABLE nppes AS
SELECT *
FROM read_json(
    getvariable('raw') || '/nppes.jsonl',
    format = 'newline_delimited',
    columns = {
        npi: 'VARCHAR', is_active: 'BOOLEAN', is_organization: 'BOOLEAN', name: 'VARCHAR',
        taxonomy_code: 'VARCHAR',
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
    issuer_id,
    npi,
    -- Some insurers publish an apostrophe as the text \u0027.
    trim(replace(replace(facility_name, '\u0027', ''''), '\u0026', '&')) AS facility_name,
    array_to_string(facility_types, ', ') AS insurer_type,
    try_cast(left(last_updated_on, 10) AS DATE) AS last_updated,
    trim(a.address) AS address,
    trim(a.city) AS city,
    upper(trim(a.state)) AS state,
    left(trim(a.zip), 5) AS zip,
    a.phone AS phone,
    p.plan_id AS plan_id,
    p.tier AS tier,
    list_contains(p.years, getvariable('plan_year')) AS right_year
FROM by_plan;

-- ---------------------------------------------------------------- filter and merge

-- Why each listing was kept or left out. The first reason that applies wins.
CREATE TEMP TABLE sorted_listings AS
SELECT
    l.*,
    CASE
        WHEN l.state IS DISTINCT FROM getvariable('state') THEN 'Address in another state'
        WHEN NOT coalesce(l.right_year, false) THEN 'Listed for another plan year'
        WHEN p.plan_id IS NULL THEN 'Plan not on the CMS medical plan list'
        WHEN l.address IS NULL OR l.address = '' THEN 'No street address'
        ELSE 'Kept'
    END AS outcome,
    -- Same NPI at the same street address is one facility, however it is spelled.
    md5(l.npi || '|' || coalesce(address_key(l.address, l.zip), clean_text(l.address) || ' ' || l.zip))[:12]
        AS facility_id
FROM listings l
LEFT JOIN plans p USING (plan_id);

CREATE TEMP TABLE facility_base AS
SELECT
    facility_id,
    any_value(npi) AS npi,
    mode(facility_name) AS facility_name,
    mode(address) AS address,
    mode(city) AS city,
    any_value(state) AS state,
    any_value(zip) AS zip,
    mode(phone) AS phone,
    mode(insurer_type) AS insurer_type,
    address_key(mode(address), any_value(zip)) AS address_key,
    count(DISTINCT issuer_id) AS insurers_listing,
    max(last_updated) AS last_updated
FROM sorted_listings
WHERE outcome = 'Kept'
GROUP BY facility_id;

CREATE TABLE facility_plans AS
SELECT
    facility_id,
    plan_id,
    any_value(issuer_id) AS issuer_id,
    string_agg(DISTINCT tier, ', ' ORDER BY tier) AS tier,
    max(last_updated) AS last_updated
FROM sorted_listings
WHERE outcome = 'Kept'
GROUP BY facility_id, plan_id;
