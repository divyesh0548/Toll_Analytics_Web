# Permit data retention (E6)

Last updated: 2026-11-25

Permit data is shared across E06 jobs and plazas. It is stored in the analytics
database (`permit_scrape_cache`) and as short-lived cache deltas in S3.

## What is stored

One row per vehicle number. The number is stored with spaces and symbols removed, in upper case.

| Column | Meaning |
|---|---|
| `vehicle_reg_no` | Vehicle number. Unique. |
| `permit_type` | Permit Type |
| `permit_authorization_no` | Permit/Authorization No |
| `permit_validity` | Permit Validity, kept as text (for example `23-12-2030`) |
| `scraped_at` | When that row was last saved |

Rows with no real permit value are not saved. A scrape that returns blank or `none` is left out, so that vehicle can be scraped again.

## How long data is kept

Database rows and S3 cache objects are retained for 10 days. The Website worker
removes expired entries at startup and every 12 hours. Database lookups and the
File Upload “already stored” count ignore rows outside the 10-day window, even
before the physical cleanup runs.

A later scrape or useful uploaded permit row for the same vehicle replaces the
database row and refreshes `scraped_at`.

Deleting an exception job or local job folder does not immediately delete
shared permit data. It expires through the 10-day cleanup.

## How E6 uses the table

For each E06 run (standalone or one-click pipeline):

1. Use useful rows from an uploaded permit file, if supplied.
2. Look up remaining ETC vehicles in the recent database cache and downloaded
   S3 cache.
3. Scrape Parivahan only for vehicles still missing from those sources.
4. Save useful uploaded and newly scraped rows back to the database and publish
   them as an S3 cache delta for later jobs.

The scraper continues to save successful rows to the database every five
minutes, so completed work can be reused if a long scrape is interrupted.
The File Upload page counts “already stored” vehicles from recent database
rows.

The exception result file (`etc_enriched.xlsx`) still contains the permit
columns for the rows in that run. It is separate from the shared permit cache.
