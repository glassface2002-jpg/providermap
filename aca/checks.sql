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

CREATE TEMP TABLE official_matches AS
    SELECT
        t.facility_id, o.category, o.address_key = t.address_key AS same_address, o.phone,
        true AS by_npi
    FROM typed t
    JOIN official_facilities o ON o.npi = t.npi
    UNION ALL
    -- Some lists have no NPIs. Those need the same type and address, and a name in common,
    -- because a neighbor in the same building can be a different company. Dialysis centers
    -- are the exception: they rarely share an address, and chains use many names.
    SELECT t.facility_id, o.category, true, o.phone, false
    FROM typed t
    JOIN official_facilities o
        ON o.category = t.registry_category AND o.address_key = t.address_key
    WHERE o.npi IS NULL
        AND (
            o.category = 'Dialysis'
            OR clean_text(o.name) IN (clean_text(t.facility_name), clean_text(t.registry_name))
            OR list_has_any(name_words(o.name, t.city), name_words(t.registry_name, t.city))
            -- Labs often sit inside someone else's building, so only the legal name counts.
            OR (
                o.category <> 'Laboratory'
                AND list_has_any(name_words(o.name, t.city), name_words(t.facility_name, t.city))
            )
        );

CREATE TEMP TABLE official_match AS
SELECT
    facility_id,
    min(category) AS category,
    bool_or(same_address) AS same_address,
    bool_or(same_address AND by_npi) AS same_npi
FROM official_matches
GROUP BY facility_id;

-- Insurers, the official lists and the registry each get one vote on the phone number. A central
-- number (toll-free, or used at five or more addresses) gets no votes from insurers, because
-- they often list a company's office for all of its locations.
CREATE TEMP TABLE phone_votes AS
WITH central AS (
    SELECT phone
    FROM insurer_phones
    JOIN facility_base USING (facility_id)
    GROUP BY phone
    HAVING is_toll_free(phone) OR count(DISTINCT address_key) >= 5
),
votes AS (
    SELECT facility_id, phone, insurers, listings, 0 AS official, 0 AS registry FROM insurer_phones
    UNION ALL
    SELECT DISTINCT facility_id, clean_phone(phone), 0, 0, 1, 0 FROM official_matches WHERE same_address
    UNION ALL
    -- The registry has one phone, which belongs to the first address.
    SELECT t.facility_id, clean_phone(n.phone), 0, 0, 0, 1
    FROM typed t
    JOIN nppes n USING (npi)
    WHERE address_key(n.places[1].address, n.places[1].zip) = t.address_key
)
SELECT
    facility_id,
    phone,
    sum(insurers) AS insurers,
    sum(listings) AS listings,
    sum(official) AS official,
    sum(official) + sum(registry) AS outside,
    if(phone IN (SELECT phone FROM central), 0, sum(insurers)) + sum(official) + sum(registry) AS votes
FROM votes
WHERE phone IS NOT NULL
GROUP BY facility_id, phone;

CREATE TEMP TABLE phones AS
WITH ranked AS (
    SELECT
        *,
        row_number() OVER (
            PARTITION BY facility_id ORDER BY votes DESC, insurers DESC, official DESC, listings DESC, phone
        ) AS place
    FROM phone_votes
),
best AS (
    SELECT * FROM ranked WHERE place = 1
),
-- What the other side says: the official or registry number, or else the insurers' number.
other AS (
    SELECT
        facility_id,
        arg_max(phone, (official, votes, phone)) FILTER (outside > 0) AS outside_phone,
        arg_max(phone, (insurers, listings, phone)) FILTER (insurers > 0) AS insurer_phone
    FROM ranked
    WHERE place > 1
    GROUP BY facility_id
)
SELECT
    b.facility_id,
    b.phone,
    CASE
        WHEN b.outside = 0 THEN o.outside_phone
        WHEN b.insurers = 0 THEN o.insurer_phone
    END AS other_phone,
    CASE
        WHEN b.outside > 0 AND b.insurers + b.outside > 1 THEN 'Confirmed'
        WHEN b.insurers > 1 AND b.votes > 0 THEN 'Insurers agree'
        WHEN b.outside = 0 AND o.outside_phone IS NOT NULL THEN 'Sources disagree'
        WHEN b.official > 0 THEN 'Official list only'
        ELSE 'One source'
    END AS phone_check
FROM best b
LEFT JOIN other o USING (facility_id);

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
    -- The registry or an official list has this exact NPI at this address.
    coalesce(m.same_npi, false) OR coalesce(list_contains(
        list_transform(t.places, lambda x: address_key(x.address, x.zip)), t.address_key
    ), false) AS npi_agrees,
    NOT is_po_box(t.address) AND (coalesce(m.same_address, false) OR npi_agrees) AS address_agrees,
    coalesce(t.last_updated BETWEEN getvariable('as_of') - 90 AND getvariable('as_of'), false)
        AS fresh
FROM typed t
LEFT JOIN official_match m USING (facility_id)
LEFT JOIN other_npi_at_address x USING (facility_id);

-- Some insurers list every NPI of a chain at every one of its addresses. An NPI that is listed at
-- several addresses does not belong to this one if the company's own NPI for it is listed here too.
CREATE TEMP TABLE sister_locations AS
SELECT DISTINCT a.facility_id
FROM checked a
JOIN checked b ON b.address_key = a.address_key AND b.category = a.category AND b.npi <> a.npi
WHERE NOT a.npi_agrees
    AND a.npi IN (SELECT npi FROM checked GROUP BY npi HAVING count(*) > 1)
    AND b.npi_agrees AND b.real_npi AND b.fresh AND b.in_directory
    AND (
        list_has_any(name_words(a.registry_name, a.city), name_words(b.registry_name, b.city))
        OR list_has_any(name_words(a.facility_name, a.city), name_words(b.facility_name, b.city))
    );

-- The insurer's directory lists the hospital, and the hospital names that insurer's marketplace plan.
CREATE TEMP TABLE confirmed AS
SELECT DISTINCT facility_id
FROM facility_plans
JOIN facility_base USING (facility_id)
JOIN hospital_plans USING (npi, issuer_id)
WHERE source = 'Directory';

CREATE TABLE facilities AS
SELECT
    facility_id,
    npi,
    coalesce(facility_name, registry_name) AS facility_name,
    category,
    address,
    city,
    state,
    zip,
    phone,
    other_phone,
    coalesce(phone_check, 'No phone') AS phone_check,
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
    npi_agrees,
    fresh,
    in_directory,
    CASE
        WHEN NOT real_npi OR NOT fresh THEN 'Low'
        WHEN NOT in_directory AND on_official_list THEN 'Medium'
        WHEN NOT in_directory THEN 'Low'
        WHEN facility_id IN (FROM sister_locations) AND on_official_list THEN 'Medium'
        WHEN on_official_list AND address_agrees THEN 'High'
        WHEN on_official_list OR address_agrees OR official_name_at_address IS NOT NULL
            THEN 'Medium'
        ELSE 'Low'
    END AS rating,
    CASE
        WHEN NOT real_npi THEN 'NPI is not an active organization'
        WHEN NOT fresh THEN 'Insurer has not updated it in 90 days'
        WHEN NOT in_directory AND on_official_list
            THEN 'Only in a price file, but on an official list'
        WHEN NOT in_directory THEN 'Only in a price file, which gives no location'
        WHEN facility_id IN (FROM sister_locations) AND on_official_list
            THEN 'NPI belongs to another location of the same company'
        WHEN on_official_list AND address_agrees AND NOT npi_agrees
            THEN 'Passed every check, but the NPI is registered at another address'
        WHEN on_official_list AND address_agrees THEN 'Passed every check'
        WHEN on_official_list AND is_po_box(address) THEN 'On an official list, address is a PO box'
        WHEN on_official_list THEN 'On an official list, address differs'
        WHEN official_name_at_address IS NOT NULL
            THEN 'Medicare has a different NPI here, maybe a new owner'
        WHEN address_agrees AND has_official_list THEN 'Address agrees, not on the official list'
        WHEN address_agrees THEN 'Address agrees, no official list for this type'
        WHEN insurers_listing > 1 THEN 'Address unconfirmed, but several insurers list it'
        ELSE 'Address unconfirmed'
    END AS rating_reason,
    -- What connects it to a marketplace plan. This is separate from the rating.
    CASE
        -- A hospital's clinics share its NPI, so only an address that belongs to the NPI counts.
        WHEN address_agrees AND facility_id IN (SELECT facility_id FROM confirmed)
            THEN 'Confirmed by both sides'
        WHEN in_directory THEN 'Listed by the insurer'
        ELSE 'Contract only'
    END AS aca_evidence
FROM checked
LEFT JOIN phones USING (facility_id);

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
        bool_or(source = 'Directory') AS has_directory,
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
        WHEN l.facilities >= 50 AND NOT l.has_directory THEN 'Price file'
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
