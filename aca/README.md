# ACA marketplace facilities

Which facilities do insurers list for ACA marketplace plans, and how much can each listing be
trusted? This builds one DuckDB database per state and plan year. It is separate from the
provider database: nothing here reads or writes `providermap.db`.

```bash
pip install -e ".[aca]"
python -m aca.run AZ 2027               # download, build, report
python -m aca.run AZ 2027 --step build  # rebuild from the files already downloaded
```

The result is `database/aca/aca_az_2027.duckdb` (not in git). A download reads about 10 GB and
takes around 15 minutes. If it stops, run it again and it continues where it left off.

## How it works

1. **Plans:** CMS's plan file says which medical plans are sold on the state's marketplace.
2. **Listings:** CMS's link file leads to each insurer's directory. Only facility records for
   those plans are kept.
3. **Checks:** every facility is compared with the national NPI registry and with Medicare's
   lists of hospitals, nursing homes, dialysis centers and more.

`download.py` does the downloading, `build.sql` makes the tables, `checks.sql` does the checks.

## The five checks

| Check | Passes when |
|---|---|
| Real NPI | The NPI is active and belongs to an organization |
| Official list | Medicare lists the same NPI (dialysis: same address, because that list has no NPIs) |
| Address | The insurer's address matches the NPI registry or Medicare |
| Duplicates | One row per NPI and street address, however it is spelled |
| Fresh | The insurer updated it within 90 days, for the right plan year |

| Rating | Meaning |
|---|---|
| High | Passed every check |
| Medium | Real and fresh, but only the address or the official list agrees. Some types, such as pharmacies and urgent care, have no official list to check |
| Low | A check failed, or nothing outside the insurer confirms the address. Low means unproven, not always wrong |

`rating_reason` says which one applies to each facility. When Medicare has a different NPI for the
same type of place at the same address, `official_name_at_address` shows Medicare's name for it.
That can be an old owner the insurer never updated, or a second NPI for the same place.

## Tables

| Table | One row is |
|---|---|
| `facilities` | A facility at one address, with its checks and rating |
| `facility_plans` | A facility listed under a plan |
| `plans` | A marketplace medical plan |
| `issuers` | An insurer, and whether its directory could be loaded |
| `quality_log` | A count of what was left out or merged, and why |
| `source_files` | A file that was read, skipped or refused |
| `official_facilities`, `nppes` | The outside sources used for checking |

## Limits

- It shows what insurers publish. Being listed does not prove a facility accepts a plan today.
- `category` follows the NPI. A clinic that bills under a hospital's NPI shows as Hospital, so do
  not read the Hospital count as a number of hospitals.
- UnitedHealthcare blocks automated downloads, so its plans are marked `Missing`.
