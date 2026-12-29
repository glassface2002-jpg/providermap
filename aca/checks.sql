-- The five quality checks, and the High / Medium / Low rating that comes from them.

CREATE TEMP TABLE typed AS
SELECT
    f.*,
    n.name AS registry_name,
    n.taxonomy_code,
    n.places,
    coalesce(n.is_active AND n.is_organization, false) AS real_npi,
    -- The registry's own type code decides the category, because insurers use their own words.
    CASE
        WHEN n.taxonomy_code IN ('261QA1903X') THEN 'Surgery center'
        WHEN n.taxonomy_code IN ('261QE0700X') THEN 'Dialysis'
        WHEN n.taxonomy_code IN ('261QF0400X') THEN 'Health center'
        WHEN n.taxonomy_code IN ('261QR1300X') THEN 'Rural health clinic'
        WHEN n.taxonomy_code IN ('261QU0200X') THEN 'Urgent care'
        WHEN n.taxonomy_code LIKE '261QR02%' THEN 'Imaging'
        WHEN n.taxonomy_code LIKE '261Q%' THEN 'Clinic'
        WHEN n.taxonomy_code LIKE '28%' OR n.taxonomy_code LIKE '27%' THEN 'Hospital'
        WHEN n.taxonomy_code IN ('314000000X', '313M00000X') THEN 'Nursing facility'
        WHEN n.taxonomy_code LIKE '251E%' THEN 'Home health'
        WHEN n.taxonomy_code LIKE '251G%' OR n.taxonomy_code LIKE '315D%' THEN 'Hospice'
        WHEN n.taxonomy_code LIKE '333%' THEN 'Pharmacy'
        WHEN n.taxonomy_code LIKE '332%' OR n.taxonomy_code LIKE '335%' THEN 'Medical equipment'
        WHEN n.taxonomy_code LIKE '291%' OR n.taxonomy_code LIKE '293%' THEN 'Laboratory'
        WHEN n.taxonomy_code LIKE '32%' THEN 'Residential treatment'
        WHEN n.taxonomy_code LIKE '1%' OR n.taxonomy_code LIKE '2%' OR n.taxonomy_code LIKE '3%'
            THEN 'Medical group or other'
        ELSE 'Unknown'
    END AS registry_category
FROM facility_base f
LEFT JOIN nppes n USING (npi);

CREATE TEMP TABLE official_match AS
SELECT
    t.facility_id,
    min(o.category) AS category,
    bool_or(o.address_key = t.address_key) AS same_address
FROM typed t
JOIN official_facilities o
    ON o.npi = t.npi
    -- The dialysis list has no NPIs, so it is matched on type and address instead.
    OR (o.npi IS NULL AND o.category = t.registry_category AND o.address_key = t.address_key)
GROUP BY t.facility_id;

-- Medicare has the same type of place at this address, but under another NPI. Often the
-- facility changed owners and the insurer still lists the old one. Home health and hospice are
-- left out: they work from office buildings, where a neighbor can be a different company.
CREATE TEMP TABLE other_npi_at_address AS
SELECT t.facility_id, string_agg(DISTINCT o.name, ' / ' ORDER BY o.name) AS official_name
FROM typed t
JOIN official_facilities o
    ON o.category = t.registry_category AND o.address_key = t.address_key AND o.npi <> t.npi
WHERE t.facility_id NOT IN (SELECT facility_id FROM official_match)
    AND o.category NOT IN ('Home health', 'Hospice')
GROUP BY t.facility_id;

CREATE TEMP TABLE checked AS
SELECT
    t.*,
    coalesce(m.category, t.registry_category) AS category,
    m.facility_id IS NOT NULL AS on_official_list,
    x.official_name AS official_name_at_address,
    coalesce(m.category, t.registry_category) IN (SELECT category FROM official_facilities)
        AS has_official_list,
    coalesce(m.same_address, false)
        OR coalesce(list_contains(
            list_transform(t.places, lambda x: address_key(x.address, x.zip)), t.address_key
        ), false) AS address_agrees,
    coalesce(t.last_updated BETWEEN getvariable('as_of') - 90 AND getvariable('as_of'), false)
        AS fresh
FROM typed t
LEFT JOIN official_match m USING (facility_id)
LEFT JOIN other_npi_at_address x USING (facility_id);

CREATE TABLE facilities AS
SELECT
    facility_id,
    npi,
    facility_name,
    category,
    address,
    city,
    state,
    zip,
    phone,
    insurers_listing,
    last_updated,
    registry_name,
    official_name_at_address,
    taxonomy_code,
    insurer_type,
    real_npi,
    on_official_list,
    has_official_list,
    address_agrees,
    fresh,
    CASE
        WHEN NOT real_npi OR NOT fresh THEN 'Low'
        WHEN on_official_list AND address_agrees THEN 'High'
        WHEN on_official_list OR address_agrees OR official_name_at_address IS NOT NULL
            THEN 'Medium'
        ELSE 'Low'
    END AS rating,
    CASE
        WHEN NOT real_npi THEN 'NPI is not an active organization'
        WHEN NOT fresh THEN 'Insurer has not updated it in 90 days'
        WHEN on_official_list AND address_agrees THEN 'Passed every check'
        WHEN on_official_list THEN 'On an official list, address differs'
        WHEN official_name_at_address IS NOT NULL
            THEN 'Medicare has a different NPI here, maybe a new owner'
        WHEN address_agrees AND has_official_list THEN 'Address agrees, not on the official list'
        WHEN address_agrees THEN 'Address agrees, no official list for this type'
        WHEN insurers_listing > 1 THEN 'Address unconfirmed, but several insurers list it'
        ELSE 'Address unconfirmed'
    END AS rating_reason
FROM checked;

CREATE TABLE issuers AS
WITH files AS (
    SELECT
        issuer_id,
        min(status) FILTER (status <> 'ok' AND status NOT LIKE 'skipped%') AS problem
    FROM source_files
    GROUP BY issuer_id
),
listed AS (
    SELECT
        issuer_id,
        count(DISTINCT plan_id) AS plans_with_facilities,
        count(DISTINCT facility_id) AS facilities
    FROM facility_plans
    GROUP BY issuer_id
)
SELECT
    i.issuer_id,
    i.issuer_name,
    CASE
        WHEN coalesce(l.facilities, 0) = 0 THEN 'Missing'
        WHEN f.problem IS NOT NULL OR l.facilities < 50 THEN 'Partial'
        ELSE 'Loaded'
    END AS status,
    CASE
        WHEN f.problem IS NOT NULL THEN f.problem
        WHEN l.facilities IS NULL THEN 'its files list no facilities for these plans'
        WHEN l.facilities < 50 THEN 'lists very few facilities'
    END AS problem,
    (SELECT count(*) FROM plans p WHERE p.issuer_id = i.issuer_id) AS plans,
    coalesce(l.plans_with_facilities, 0) AS plans_with_facilities,
    coalesce(l.facilities, 0) AS facilities,
    i.index_url
FROM read_csv(getvariable('raw') || '/issuers.csv', all_varchar = true, quote = '"', escape = '"') i
LEFT JOIN files f USING (issuer_id)
LEFT JOIN listed l USING (issuer_id);

-- What was left out and why, so nothing disappears silently.
CREATE TABLE quality_log AS
SELECT 'Listing left out' AS step, outcome AS detail, issuer_id, count(*) AS row_count
FROM sorted_listings
WHERE outcome <> 'Kept'
GROUP BY outcome, issuer_id
UNION ALL
SELECT 'Repeated listing merged', 'Same NPI, address and plan', issuer_id,
    count(*) - count(DISTINCT (facility_id, plan_id))
FROM sorted_listings
WHERE outcome = 'Kept'
GROUP BY issuer_id
UNION ALL
SELECT 'Possible duplicate, kept', 'Same name and address, different NPI', NULL, coalesce(sum(n), 0)
FROM (
    SELECT count(*) AS n
    FROM facilities
    GROUP BY clean_text(facility_name), address_key(address, zip)
    HAVING count(DISTINCT npi) > 1 AND address_key(address, zip) IS NOT NULL
)
UNION ALL
SELECT 'Failed check', check_name, NULL, count(*)
FROM (
    UNPIVOT (SELECT real_npi, on_official_list OR NOT has_official_list AS on_official_list,
                    address_agrees, fresh FROM facilities)
    ON real_npi, on_official_list, address_agrees, fresh
    INTO NAME check_name VALUE passed
)
WHERE NOT passed
GROUP BY check_name;
