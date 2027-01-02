# Changelog

All notable changes to this project are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- **ACA marketplace facility database** (`aca/`): which facilities insurers list for marketplace
  plans in 41 states and DC, 2027. Its own DuckDB database, with five quality checks and a
  High / Medium / Low rating for every facility. Price files fill in for insurers whose
  directories cannot be downloaded. `aca_evidence` says what connects each facility to a
  marketplace plan; Arizona hospitals are also checked against their own price files.
  Phone numbers are compared with Medicare, HRSA and the NPI registry, and `phone_check` says
  how well each one is backed up. An NPI listed at the address of another location of the same
  company no longer counts as High.
  See `aca/README.md`.
- **Click a dot to see who the providers are (private lookup).** `build-map-data
  --private-out DIR` also writes `providers_private.parquet` (name, credentials, specialty,
  NPI, practice site, placed at the same points as the public map). That file never goes in
  this repository: the dashboard fetches it at run time from a private GitHub repository
  with a read-only token kept in Streamlit's secrets (`dashboard/private_lookup.py`), and
  lists only the providers at the clicked dots (up to 300, with a name / specialty / NPI
  search). Streamlit's table download is turned off in `.streamlit/config.toml`. Without the
  secret the feature is off. The private file, `private_data/` and `.streamlit/secrets.toml`
  are gitignored, and a test fails if git tracks a private provider list.
- **New Insights tab** (`dashboard/insights.py`): facts computed from the data, a specialty
  explorer with a state map, physician / advanced-practice split by state, providers grouped
  by how many share a place, the largest named sites, and top cities.
- **Provider type inferred from specialty where the source has none.** Cigna's
  directory carries no credentials, so the Arizona and Rhode Island rows used to
  show as one gray "Not assessed" colour. `providermap/map_data.py` now infers
  Physician / Advanced Practice Provider / Other clinician from the specialty name
  (nurse practitioner, physician assistant, nurse anesthetist, nurse midwife and
  clinical nurse specialist are advanced-practice; a specialty containing
  "Physician" is a physician; anything else is another kind of clinician) and
  records `provider_type_source` so the dashboard labels these as inferred in the
  legend, the provider card, the click-to-list table and the Data quality tab.
  Types a dataset supplied itself (AdventHealth) are never overwritten. For
  Arizona that is 56% Physician, 20.5% Advanced Practice, 18.7% Other clinician,
  4.7% with no specialty and so still "Not assessed".
- **Arizona provider run added to the dashboard data.** 34,589 providers from a
  full-state Cigna FHIR run (185,845 locations walked, 0 errors, 13.4 hours),
  geocoded and added as a third dataset ("Arizona") alongside AdventHealth and
  Rhode Island: 90% placed at street level, the rest at their ZIP code. Choose
  State = AZ with the Hospitals layers on to see providers, trauma centers and
  NICUs together.
- **Trauma-center and NICU layers on the dashboard map.** New
  `providermap build-hospital-data --trauma CSV --nicu CSV` geocodes the two
  hospital directories into `dashboard/data/hospitals.parquet`. In the map tab a
  "Hospitals" control draws tinted rings (coloured by level) beneath the provider
  dots, so dots stay clickable. The rings follow the State filter, and the State
  list now also offers states that have hospitals but no providers. Trauma
  rings default to ACS-verified centers only, because the source's unverified
  levels look inconsistent between states (79% of Arizona's listed as Level I,
  against 10% in Texas). The Data quality tab reports placement precision and
  which states a source lacks.
- **City-centre fallback in the geocoder.** `providermap/geocode.py` now places an
  address with no street or ZIP match at its city's centre (`precision="city"`),
  after trying its ZIP code, using the same offline ZIP data.
- **Map dots scale with zoom.** The dashboard's location map now uses deck.gl
  (`st.pydeck_chart`) instead of Plotly markers: dot radius is in real-world
  metres (area proportional to provider count) clamped between 4 and 24 px, so
  dots stay visible zoomed out, grow smoothly as you zoom in, and stop at a cap.
  The old sizing scaled against the largest site and drew 96% of locations at
  4 px or less. Includes a hand-made colour legend and a `pydeck` pin.
- **State codes are normalised** when the map snapshot is built (the AdventHealth
  directory contains typos such as `Fl`, `fL`, `Co`, which split a state into
  several entries in the filter).
- **Map dashboard** (`dashboard/app.py`) and **`providermap build-map-data`**.
  `build-map-data` geocodes one or more `providers.xlsx` exports through the
  US Census batch geocoder (`providermap/geocode.py`: deduplicated by
  address, resumable CSV cache, ZIP-centre fallback labelled
  `precision="zip"`) and writes a committed Parquet snapshot plus
  `build_info.json` (`providermap/map_data.py`). The Streamlit dashboard reads
  only that snapshot: filters, KPI tiles, a location/density map with
  click-to-list, insight charts, provider search, and a Data quality tab.
  New optional `dashboard` extra; CI now installs it so the tests can import
  their dependencies. Fields a run never collected are labelled
  `Not assessed` / `Unknown` rather than left blank.
- **National discovery mode for the Cigna FHIR provider dataset adapter —
  built, offline-validated, and rejected for production use.**
  `adapters/providers/cigna_fhir/` ships a working, production-verified
  **state-scoped** discovery strategy (`Location?address-state=X` → batched
  `PractitionerRole` lookups, with checkpoint/resume and bounded
  concurrency). An initial small-scale probe suggested an unscoped
  `PractitionerRole` traversal (avoiding per-location enumeration entirely)
  returned a complete relationship graph, and a national discovery
  architecture was designed, approved
  ([`docs/adr/0001-national-discovery-strategy.md`](docs/adr/0001-national-discovery-strategy.md)),
  and built: `discovery.py`'s `NationalDiscovery` and `resource_spool.py`'s
  `ResourceSpool`, opt-in via `cigna_fhir_discovery_mode: "national"`,
  passing all thirteen offline validation criteria (V1-V13, including
  export-equivalence) against synthetic fixtures. A later live validation
  against the real `fhir.cigna.com` server at production pagination scale
  reversed the original finding the design rested on: the national/`_include`
  traversal silently dropped data on 33 pages (`HTTP 200`, `total:0`),
  recovering only 40,555 of 42,108 expected locations — 228 role-bearing
  locations and 831 role ids missing with no error signal at all, a defect no
  offline fixture test could surface. That defect, plus OR-list batching and
  alternate-anchor traversals already ruled out earlier, closed every
  alternative investigated — per-location state-scoped discovery is the
  correct and only production discovery architecture for this adapter. The
  national-mode code is **not removed**; it remains opt-in and
  offline-tested, but must never be selected against the real API. See
  [`docs/adr/0002-close-alternate-discovery-traversals.md`](docs/adr/0002-close-alternate-discovery-traversals.md)
  (supersedes ADR-0001) and
  `adapters/providers/cigna_fhir/NATIONAL_DISCOVERY_DESIGN.md`'s status
  notice for the full evidence and decision. The existing state-scoped
  adapter is unaffected; remaining work targets making it production-ready
  (streaming/memory, checkpoint tuning), not a new traversal strategy.
- **`providermap export-organizations`** - a fourth workbook,
  `organizations.xlsx`, alongside the three `providermap export` already
  writes. One row per organization plus a linked-provider count (from
  `provider_organizations`), rows with no website highlighted, and a
  "Website Coverage" tab breaking down how many organizations have a
  website at each confidence level. `ingest-organizations` /
  `enrich-organizations` / `link-organizations` only ever wrote to the
  SQLite database directly; this is the first human-readable output for
  any of that data.
- **`organizations.website_checked_at` (schema v5)** - fixes
  `enrich-organizations` re-guessing domains for every hospital that has
  ever come up empty, on every single run. A lookup that finds nothing now
  stamps `website_checked_at` (`Database.mark_website_checked()`) the same
  way a successful one does, so `organizations_missing_website()` can skip
  organizations checked within `organizations.website_recheck_after_days`
  (default 30) instead of re-trying every one of them every time.
  `--older-than DAYS` on `enrich-organizations` overrides the config default
  for one run; `--older-than 0` forces a full re-check regardless of when
  each organization was last attempted.
- **CMS auto-fetch + Wikidata-backed website discovery** (ROADMAP.md
  follow-on work). Two changes to remove manual steps from the organization
  pipeline:
  - `cms_hospitals` now auto-fetches the current CMS dataset itself by
    default (`organizations.cms_hospitals_csv_path: null`) via CMS's
    metastore API, keyed by the dataset's permanent identifier
    (`xubh-q36u`) rather than a hardcoded download URL, which changes every
    time CMS republishes the file. Setting the config value to a path still
    works, for a pinned copy or offline testing.
  - New `providermap/wikidata_hospitals.py`: one bulk SPARQL query fetches
    every US hospital Wikidata has a community-verified official website
    for (~2,800 of ~4,400 tagged). `enrich-organizations` tries this first
    - a genuine match is reported as `Confidence.HIGH`, since the website
    itself is verified data, not a guess - and only falls back to the
    existing domain-guessing heuristic for organizations Wikidata doesn't
    cover.
  - Fixed a real bug caught while verifying the live CMS schema: the
    adapter was reading a `"Phone Number"` column that doesn't exist in the
    actual dataset (it's `"Telephone Number"`) - every phone number would
    have silently come back `None` against real data. Only ever exercised
    against this project's own synthetic test fixtures before, which shared
    the same wrong assumption.
- **Provider ↔ organization linking** (`providermap/organization_linking.py`,
  ROADMAP.md stage 5 - completes the organization staged plan). Populates
  `provider_organizations`, matching a provider's `hospital_affiliation`
  (preferred) or `practice_name` against `organizations.normalized_name` -
  **exact match only, deliberately never fuzzy**: unlike website enrichment's
  low-confidence guess, a wrong organizational link corrupts the answer to
  this project's actual purpose (where a provider practices), so an
  unmatched provider is left unlinked rather than guessed at.
  - `Database.link_provider_organization()` - idempotent via the existing
    `UNIQUE(provider_id, organization_id)` constraint.
  - `Database.providers_for_organization_linking()` - only providers with a
    practice_name/hospital_affiliation signal, not already linked, so
    re-running is cheap.
  - New `providermap link-organizations [--limit N] [--dry-run]` CLI
    command - pure local database work, no network access.
- **Best-effort hospital website enrichment** (`providermap/website_enrichment.py`,
  ROADMAP.md stage 4). Given only an organization's name, generates candidate
  domains (progressively stripping trailing generic words like "Medical
  Center") and verifies each actually resolves before reporting it - never
  presented as authoritative:
  - `Confidence.HIGH` is never returned - only `LOW` (domain resolves, no
    name match) or `MEDIUM` (the organization's name appears on the page).
  - `Database.set_organization_website()` - deliberately separate from
    `upsert_organization()` so a later CMS re-import (no website field)
    can never silently erase a previously-discovered website.
  - New `providermap enrich-organizations [--limit N] [--dry-run]` CLI
    command; makes live requests to arbitrary candidate domains, so (unlike
    `ingest-organizations`) it requires a real contact email configured,
    same as the provider-scraping commands.
  - Network access is injected as a callable so the candidate-generation and
    confidence-scoring logic is fully unit-testable offline; only
    `http_domain_checker()` (the real implementation) touches the network.
- **CMS hospital organization adapter** (`adapters/organizations/cms_hospitals/`)
  - the first concrete `OrganizationAdapter` (ROADMAP.md stage 3). Ingests
  CMS's public "Hospital General Information" CSV - a manual bulk download,
  not a live fetch (see the adapter's module docstring for why) - mapping its
  real published columns (`Facility ID`, `Facility Name`, `Address`, ...)
  onto `Organization` rows.
  - `Database.upsert_organization()` dedupes on `(source, source_id)`,
    mirroring `upsert_provider`'s approach without the change-log machinery
    (organization fields aren't tracked field-by-field yet).
  - New `providermap ingest-organizations [--org-adapter NAME] [--dry-run]`
    CLI command; `--org-adapter cms_hospitals` is the default.
  - New `providermap.parser_utils.normalize_org_name()`, reusable by any
    future organization adapter.
  - New `organizations.cms_hospitals_csv_path` config setting.
  - `adapters/providers/adventhealth/` relocation (previously
    `adapters/adventhealth/`) so the tree is symmetric with
    `adapters/organizations/` - purely a Python import path move, no
    behavior change (`AdventHealthAdapter.name` is still `"adventhealth"`).
- **Organization architecture foundation** (schema v4) - the first step of
  growing ProviderMap into a provider → organization → location platform
  (see `ROADMAP.md`). Additive only, nothing scraped or imported yet:
  - `Organization` dataclass in `providermap/models.py`.
  - Three new tables via `CREATE TABLE IF NOT EXISTS` (safe on existing
    databases): `organizations`, `provider_organizations`, and a seeded
    `sources` provenance lookup. `SCHEMA_VERSION` 3 → 4.
  - `adapters.organizations.base.OrganizationAdapter` contract
    (`discover` / `extract` / `normalize`) + a parallel
    `ORGANIZATION_ADAPTERS` registry. Empty until the first concrete source
    ships.
  - The provider pipeline, the AdventHealth adapter, and every existing test
    are untouched; `tests/test_organizations.py` verifies the new schema is
    additive and the v3 → v4 migration loses no provider data.
- **Optional Playwright-rendered fetch backend** (`providermap/render.py`,
  `site.fetch_mode: "playwright"`, `pip install -e ".[render]"`) for sites
  whose bot-management blocks plain HTTP clients. Implements the same
  `AsyncFetcher` protocol as `net.py`'s `Fetcher`, so nothing in
  `pipeline.py` changed. No bypass/evasion techniques - a normal page load,
  same as an interactive browser.
- **JSON-LD-primary profile parsing**
  (`parser_utils.parse_jsonld_physician`, wired into the AdventHealth
  adapter's `parse_profile_html`) - reads schema.org `Physician` markup when
  a site publishes it, falling back to the existing HTML title-scraping only
  when it doesn't. Adds six new `Provider` fields: `hospital_affiliation`,
  `accepting_new_patients`, `rating`, `rating_count`, `languages`,
  `insurance_accepted` (additive schema migration, v2 -> v3).
- **`providermap trial [--n 10]`** - a live, single-command rehearsal
  (discover real URLs, enrich a handful for real, auto-export) distinct from
  the offline `providermap test` and from the `scrape --limit N` + `export`
  two-step flow.
- `PROJECT_STATE.md` - a living summary of what's actually verified working
  against the live AdventHealth site.

### Changed

- **The Map is now the first tab**, and a dataset that never assessed site confidence (Cigna)
  no longer offers a "Color by site confidence" option, shows the physician share instead of
  "High-confidence sites", and hides the confidence table in the click panel.
- **The Census geocoder is more forgiving.** Requests are now 2,500 addresses instead of
  10,000, so a slow service no longer times out a whole batch (each saved chunk is kept in the
  cache), a timeout or server error is retried up to three times, and `build-map-data`
  prints "geocoded N of M new addresses" after each chunk. If the service answers a request
  with a server error, the request is split in half repeatedly to find the address it rejects;
  that address is placed by ZIP or city (and tried again next run) while the rest are kept,
  and a run with more than 20 rejected addresses stops as a service outage. Line breaks inside
  an address are collapsed so they cannot corrupt the batch file.
- **The dashboard now publishes counts only.** `providermap build-map-data` no longer
  writes provider rows. It writes `locations.parquet` (one row per map point with
  provider counts by type and confidence, top specialties, and a site name and street
  address only where five or more providers share the point), `by_state.csv`,
  `by_specialty.csv` and `build_info.json`. Names, NPIs, phone numbers and profile links
  are never read. The "Find a provider" tab, the specialty and accepting-new-patients
  filters and the click-to-list provider table are gone; clicking a dot shows counts.
  A test fails if the committed snapshot has person-level columns or if git tracks a
  database or `providers.xlsx` file, and `*.xlsx` is now gitignored.
- **National overview tab.** US map of providers per state for the chosen dataset, grey
  where the dataset has no data, with states covered, an "as of" date, and a note that
  counts are providers listed in each source directory, not all providers in a state.
  Datasets are now chosen one at a time (the one with the most providers is the default).
- **`build-map-data` reads a database copy.** `--input "Cigna=copy.db"` summarizes the
  active providers of a copy of a pipeline database, read-only, limited to finished
  states given by `--done-states` or `--done-dir`. A database without that list is
  refused. A map draws at most 25,000 points, and a dataset above that starts on its
  biggest state.

### Fixed

- **`SitemapSource` was silently discovering zero URLs from sitemaps whose
  `<sitemapindex>` children have no naming convention.** AdventHealth's
  `sitemap.xml` splits into 15 generically-named children (`?page=1`..`15`);
  the doctor directory turned out to live entirely in child #8. The previous
  keyword/child-count heuristic in `_expand()` never recursed into it. Now
  expands every child unconditionally (bounded by a safety-valve cap, not a
  targeting heuristic). See `tests/test_sources.py`.
- Bumped `selectolax` from `0.3.21` to `0.4.10`. The old pin predates Python
  3.14 and has no prebuilt Windows wheel for it, so `pip install` fell back
  to compiling from source and failed without Microsoft's C++ Build Tools
  installed. `0.4.10` ships a prebuilt `cp314-win_amd64` wheel. Verified as a
  drop-in replacement: full test suite passes unchanged against it.
- `playwright==1.48.0` pins `greenlet==3.1.1` exactly, which has no
  prebuilt Python 3.14 wheel and fails to build without MSVC Build Tools.
  Bumped to `playwright==1.61.0`, whose `greenlet` requirement is a range
  satisfied by the prebuilt `3.5.3` wheel.

### Known limitations

- AdventHealth's rendered profile page is currently blocked by Akamai
  bot-management for both plain HTTP and a non-evasive Playwright browser
  (verified directly - see `PROJECT_STATE.md`). JSON-LD, the HTML-scraping
  fallback, and location-count/site-confidence accuracy are all affected;
  discovery and vCard-sourced enrichment are not.

## [1.0.0] - 2026-07-16

Initial public release. ProviderMap generalizes what began as a
single-purpose AdventHealth scraper into a reusable, adapter-based
provider-directory ingestion pipeline.

### Added

- **Adapter framework** (`adapters/base.py`) - site-specific knowledge (URL
  shapes, HTML structure, available endpoints) is isolated behind a
  `SiteAdapter` interface. AdventHealth ships as the reference adapter
  (`adapters/providers/adventhealth/`).
- **Source discovery**, cheapest-first: XML sitemap → Drupal JSON:API →
  Drupal views AJAX → HTML listing scrape. Auto-probed on each run, or
  pinned via `site.force_source` in config.
- **NPPES integration** for authoritative individual-vs-organization
  classification, with a configurable policy (`nppes.enabled`,
  `npi.checksum`, `npi.require_nppes`) and a circuit breaker so a failing
  registry degrades the run to heuristic classification instead of stalling
  it.
- **Incremental updates**: content-hash change detection, a field-level
  `provider_changes` audit trail, `is_active` soft-deactivation (providers
  who leave a directory are marked inactive, never deleted), and automatic,
  idempotent schema migrations.
- **Dry-run mode** (`--dry-run`) - a genuine rehearsal that reads and dedupes
  exactly as a live run would, then rolls back every write.
- **Offline test mode** (`providermap test`) - a deterministic, adversarial
  100-record fixture dataset exercising every classification and validation
  rule with zero network access.
- SQLite schema with dedupe enforced by `UNIQUE` constraints (not
  application code), foreign keys with `ON DELETE CASCADE`, and indexes on
  every column used in a `WHERE` clause.
- Excel export: `providers.xlsx` (with a "Departed" tab), `excluded_records.xlsx`,
  and `summary.xlsx` (run history, recent changes, duplicate-review queue).
- CLI commands: `test`, `investigate`, `discover`, `scrape`, `refresh`,
  `export`, `status`, `changes`, `query`.
- Full type hints across `providermap/` and `adapters/`, dataclass models
  (`Provider`, `Location`, `ExcludedRecord`, `RunRecord`, ...) in place of
  untyped dicts, and a clean `mypy --strict`-adjacent pass.
- Windows support: `setup.ps1`, `run.bat`, UTF-8 console handling, and the
  Selector event loop policy (avoids a known Proactor/httpx shutdown issue).
- pytest suite (100 tests) covering parsing, classification, database dedupe,
  incremental change detection, schema migration, dry-run rollback, and a
  full offline pipeline integration test.
- `pyproject.toml` with Black, Ruff (including import sorting), and mypy
  configuration; a GitHub Actions workflow running lint, type-check, and
  tests on every push and PR across Python 3.10-3.12; a `Dockerfile` and
  `docker-compose.yml`.

### Changed

- Project renamed from a single-purpose "AdventHealth scraper" to
  **ProviderMap**, a general-purpose pipeline with AdventHealth as its first
  adapter, in anticipation of supporting additional health systems.

### Known limitations

See the README's "Known limitations" section - notably, the AdventHealth
adapter's specialty-field extraction is inferred from `<title>`/`og:title`
rather than confirmed against a live DOM inspection, and secondary practice
locations are counted (for confidence scoring) but not yet individually
captured.
