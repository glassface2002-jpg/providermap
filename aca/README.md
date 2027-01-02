# ACA marketplace facilities

Which facilities do insurers list for ACA marketplace plans, and how much can each listing be
trusted? This builds one DuckDB database per state and plan year, plus one with every state together. It is
separate from the provider database: nothing here reads or writes `providermap.db`.

```bash
pip install -e ".[aca]"
python -m aca.run AZ 2027                # one state: download, build, report
python -m aca.run ALL 2027               # all 41 states and DC
python -m aca.run ALL 2027 --step checks # refresh the official lists, price files and registry only
python -m aca.run AZ 2027 --step hospitals # reread the hospitals' own price files
python -m aca.run ALL 2027 --step build  # rebuild from the files already downloaded
```

The results are `database/aca/aca_az_2027.duckdb` and so on, and `aca_all_2027.duckdb` (not in
git). All 42 read well over 75 GB, so leave it running. It only uses part of the processor. If a download stops, run it again and it continues where it left off. If one file
failed, the insurer shows as `Partial`: run that state again.

## How it works

1. **Plans:** CMS's plan file says which medical plans are sold on the state's marketplace.
   Georgia publishes its own. `state_exchanges.py` handles the states not on HealthCare.gov.
2. **Listings:** CMS's link file leads to each insurer's directory. For the state-run marketplaces
   there is no such file, so the links are in `state_exchange_insurers.csv`. Many insurers share one file
   between states, so each file is read once and split by state. Only facility records for
   those plans are kept.
3. **Price files:** when an insurer's directory cannot be downloaded, its public price files show
   which NPIs have a contract. This covers UnitedHealthcare, Blue Cross NC, Kaiser, Cigna in
   Colorado, Harvard Pilgrim, Moda, Sentara, UPMC, and Anthem in Colorado, Nevada and Virginia.
4. **Checks:** every facility is compared with the national NPI registry and with government lists
   of hospitals, nursing homes, pharmacies, medical suppliers, labs, health centers and more.

5. **Hospitals' side:** hospitals must publish their prices by insurer and plan.
   `hospital_files.py` looks for the insurer's marketplace plan there. Only Arizona so far.

`download.py`, `price_files.py` and `hospital_files.py` do the downloading, `build.sql` makes the tables, `checks.sql` does the checks.

## The five checks

| Check | Passes when |
|---|---|
| Real NPI | The NPI is active and belongs to an organization |
| Official list | A government list has the same NPI. Lists without NPIs need the same type, address and name |
| Address | The insurer's address matches the NPI registry or Medicare |
| Duplicates | One row per NPI and street address, however it is spelled |
| Fresh | The insurer updated it within 90 days, for the right plan year |

| Rating | Meaning |
|---|---|
| High | Passed every check |
| Medium | Real and fresh, but only the address or the official list agrees. Some types, such as doctors' offices and urgent care, have no official list to check |
| Low | A check failed, or nothing outside the insurer confirms the address. Low means unproven, not always wrong |

`rating_reason` says which one applies to each facility. When Medicare has a different NPI for the
same type of place at the same address, `official_name_at_address` shows Medicare's name for it.
That can be an old owner the insurer never updated, or a second NPI for the same place.

Some insurers list every NPI of a chain at every one of its addresses. When the company's own NPI for
an address is listed there too, the others drop to Medium. When it is not, the facility stays High,
because the place is real, and `rating_reason` says the NPI is registered at another address. Many
companies use one NPI for all of their locations.

## ACA evidence

The ACA does not certify facilities, and no government list says which ones take marketplace
plans. `aca_evidence` says what connects a facility to one. It is separate from the rating, which
only says whether the facility and its address are real.

| Evidence | Meaning |
|---|---|
| Confirmed by both sides | The insurer's directory lists the hospital, and the hospital's own price file names that insurer's marketplace plan or network |
| Listed by the insurer | In the insurer's directory under a marketplace plan |
| Contract only | Only in an insurer's price file |

- Only Arizona hospitals have been checked. Add websites to `hospital_sites.csv` and insurer names
  to `INSURERS` in `hospital_files.py` for other states.
- Not confirmed does not mean out of network. Many hospitals only write "All commercial plans",
  some have no readable file, and other types of facility do not publish one.
- Most hospital files describe 2026 contracts.
- Some Blue Cross matches rest on its Neighborhood network, which employers may use too.

## Phone numbers

Insurers often list a wrong number or a company's central office. So the insurers, the official
lists and the NPI registry each get a vote, and `phone` is the number with the most votes. A
toll-free number, or one used at five or more addresses in the state, gets no votes from insurers.
When the insurers and the other sources differ, `other_phone` keeps the number that was not chosen.

| `phone_check` | Meaning |
|---|---|
| Confirmed | An official list or the registry agrees with another source |
| Insurers agree | Two or more insurers give it, but no official list or registry does |
| Official list only | From Medicare or HRSA. The insurers give none, or only a central number |
| Sources disagree | One insurer says this, and an official list or the registry says another |
| One source | Nothing to compare it with |
| No phone | No usable number anywhere |

Medicare's surgery center list has no phone numbers, so those rely on the registry.

## Tables

| Table | One row is |
|---|---|
| `facilities` | A facility at one address, with its checks and rating |
| `facility_plans` | A facility listed under a plan |
| `plans` | A marketplace medical plan |
| `issuers` | An insurer, and whether its directory could be loaded |
| `hospital_plans` | A marketplace insurer that a hospital names in its own price file |
| `quality_log` | A count of what was left out or merged, and why |
| `source_files` | A file that was read, skipped or refused |
| `official_facilities`, `nppes` | The outside sources used for checking |

## Limits

- It shows what insurers publish. Being listed does not prove a facility accepts a plan today.
- `category` follows the NPI. A clinic that bills under a hospital's NPI shows as Hospital, so do
  not read the Hospital count as a number of hospitals.
- It covers the 29 states on HealthCare.gov, plus CO, DC, GA, ID, IL, KY, MD, ME, NJ, NV, PA, VA
  and WA. Not included: CA, CT, MA, MN, NM, NY, OR, RI and VT.
- CMS has not published 2027 plan lists for state-run marketplaces. Except for Georgia, the 13 use
  the 2026 list, so plans new in 2027 are left out. `facility_plans.plan_year` says which year the
  insurer listed the facility for.
- The 13 have bigger gaps than the 29. Large insurers with no usable source include Blue Cross of
  Idaho, Horizon (NJ), Health Plan of Nevada, Geisinger and Capital Blue Cross (PA), Premera and
  Regence (WA).
- Price files show a contract, not a location, and describe the 2026 network. The address comes from
  the NPI registry. A facility found only there is Medium if an official list has it, otherwise
  Low, never High. `in_directory` and `facility_plans.source` tell them apart.
- Anthem and Kaiser Northwest mix employer networks into one price file. Only providers tagged with
  the plan's own network are kept (`NETWORKS` in `price_files.py`).
- UnitedHealthcare labels its price files by product, so all of a product's plans get the same
  facilities. Part of Blue Cross NC's plans have no usable price file.
- Wellmark (Iowa and South Dakota), MercyCare (Wisconsin) and one UnitedHealthcare company in
  Arizona are still `Missing`. Check `issuers` before comparing states.
- West Virginia, Delaware and Wyoming are nearly all Low because their main insurers' files were
  last updated in September 2026. `rating_reason` separates that from an address problem.
