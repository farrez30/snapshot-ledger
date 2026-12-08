# snapshot-ledger

A small Python library and CLI for datasets that get published every month and sometimes republished. Each file becomes an immutable release. An analysis records exactly which releases it read, so last quarter's numbers can be reproduced after the data has been corrected.

It uses only the standard library and SQLite. Tests need pytest.

A one-page walkthrough with a diagram of the release flow and the two Q1 runs side by side: https://farrez30.github.io/snapshot-ledger/

## Run it

```sh
pip install -e ".[test]"
sh examples/demo.sh
pytest
```

The demo ingests three files of made-up forest loss figures (hectares per region), runs a quarterly total, ingests a correction for January, then replays the first run.

```
$ snapshot-ledger ingest examples/2026-02-03.csv --dataset forest-loss --covers 2026-02..2026-03
forest-loss 2026-02 v1 sha256:4bdec7ee3341
forest-loss 2026-03 v1 sha256:4bdec7ee3341  missing: chaco
```

```
--- current view, after the revision
2026-Q1
region         total    months
atlantic-east  189      2
cerrado-south  2462.5   3
chaco          805      2
north-basin    3885.95  3
pantanal       636.5    3
missing: atlantic-east in 2026-01
missing: chaco in 2026-03
result sha256: 8f75f19b7829ef30db9ad580d548974e2ae0cc98b71d64894febf1f438501032

--- same run, replayed from its manifest
2026-Q1
region         total    months
atlantic-east  285      3
cerrado-south  2462.5   3
chaco          805      2
north-basin    3696.25  3
pantanal       643.75   3
missing: chaco in 2026-03
result sha256: ab4ff6b497bc229bee0d7faf8eeeba0ce858429148d2d9d43703fd20d3cf77cf

--- what the revision changed
forest-loss 2026-01  v1 -> v2  total 2751.75 -> 2838.2
region         change          old     new     pct
atlantic-east  became_missing  96      -       -        WARN
north-basin    changed         1200.5  1390.2  +15.80%  WARN
pantanal       changed         215.25  208     -3.37%
2 warning(s) at threshold 10.0%
```

The replay returns the figures from before the revision, with the same result hash, even though January has since been republished.

## How it works

**Releases.** One ingested file produces one release per month it covers. A release is keyed by dataset, period, version and the sha256 of the source file. The raw file is stored unchanged under `raw/<dataset>/<sha256>.csv`. Parsed values go into SQLite as exact decimals.

**Republishing.** Ingesting a file for a period that already has a release adds the next version. Nothing is overwritten or deleted, and SQLite triggers reject `UPDATE` and `DELETE` on the three data tables. Ingesting the same bytes again for the same dataset does nothing.

**Files that span months.** The caller declares the range with `--covers 2026-02..2026-03`. Rows outside it are an error. A month inside the range with no rows still gets a release, so the gap is recorded instead of silently skipped.

**Missing is not zero.** For each release, every region the dataset has ever listed is marked `present` or `missing`. An absent row and an empty value both mean missing. A literal `0` is a value. Totals sum only present values and list the gaps next to the result.

**Views.** `current_releases` is the latest version of each period. `as_of` returns the latest version of each period among releases published at or before a timestamp. The publication time is supplied by the caller (`--at`), defaulting to now.

**Run manifests.** `totals --manifest-out` writes the ids, versions and checksums of the releases a run used. `totals --manifest` re-reads exactly those releases. It refuses to run if a release no longer matches the manifest or a raw file no longer matches its checksum. A month that was absent at the time stays absent on replay, even if it was published later.

**Diffs.** `diff` compares two versions of one period per region: changed values with absolute and percentage change, regions that became missing or present, and new regions. Changes above `--warn-pct` (default 10) are flagged, and so is any region that lost its value. `--fail-on-warn` turns warnings into exit code 1 for use in a pipeline.

## Why SQLite and a folder

I know SQL well, and the model here is small: a few tables, a view, a handful of queries. SQLite gives transactions, constraints and triggers with no server. The raw files sit in a plain folder so the original bytes can always be checked against their hash.

Parquet and an orchestrator such as Dagster would be the wrong size. There is one measure per region per month, so there is nothing for columnar storage to win, and scheduling is out of scope here.

At real scale this would change:

- Raw and parsed data would live in object storage, partitioned by dataset and period, with Parquet for the parsed side.
- The release catalogue would need many concurrent writers. SQLite serialises writers with a lock, which is fine on one machine and not across many.
- A table format that already has snapshots and time travel (Iceberg or Delta, which I have read about but not run) would replace some of this code.
- Ingest would be scheduled and monitored by something other than a person at a terminal.

## Limits

- The set of known regions only grows. A region first seen in March is not retroactively marked missing in January's release, because that release is immutable.
- Idempotency is by file bytes. The same numbers saved with a different row order become a new version, and `diff` will show no changes.
- Publication times are trusted input. Nothing here signs them.
- The triggers stop mistakes through the API. Someone with write access to `ledger.db` can drop them. The checksum check on raw files catches edits to the files, not to the database.
- One value per region per month, as decimals between 1e-30 and 1e30. No units, no geometry, no CRS.
- A file is read into memory whole and limited to 64 MiB. Region labels are limited to 100 characters.
- Region names are compared exactly after Unicode normalisation, so `North` and `north` are different regions.
- Negative values are accepted. The code does not know what a region's figures mean.

Input handling and what is not defended against are in [SECURITY.md](SECURITY.md).

## What this is not

It is not a geospatial pipeline, and I have not worked with Earth observation data. Regions are plain labels, the figures are made up, and nothing here reads rasters or vectors. It implements one idea, immutable versioned releases with reproducible analyses, at the size where the whole thing fits in your head.

## Tests

`pytest` runs 200 tests with 99% branch coverage (CI fails under 95%).

| Area | What is checked |
|---|---|
| Model | versions only grow, republish twice, idempotent re-ingest, files spanning two months, empty periods, missing versus zero, current and as-of views |
| Boundaries | a release published exactly at the as-of time, a change of exactly the warning threshold, December into January, 64-character dataset names, 1e30 |
| Hostile input | dataset names like `../x`, numbers like `1_000`, `NaN` and non-ASCII digits, control characters in region labels, oversized fields and files, malformed manifests |
| Integrity | edited or missing raw files, a manifest that names the wrong release, dataset or quarter, a half-written raw file left by a crash, a failed write rolling back |
| Concurrency | six writers on one store get distinct versions, and the same file ingested six times at once makes one release |
| Random histories | 25 seeded sequences of republishes. Every earlier run replays to the same numbers and hash, and the store invariants hold |
| CLI | exit codes, no traceback for a bad store, database or manifest |

`scripts/mutation_check.py` checks the tests themselves. It breaks the code in 46 ways, one at a time (`<` for `<=` in the as-of query, parsing through `float`, dropping the manifest checksum check, storing missing as zero, accepting `../` in a dataset name), and fails if any run still passes. All 46 are caught. It takes about 12 minutes.

CI also runs ruff, `mypy --strict`, bandit and pip-audit. The package has no runtime dependencies, so the audit covers the dev tools only.

## Layout

```
src/snapshot_ledger/store.py     schema, ingest, as-of and current queries
src/snapshot_ledger/analysis.py  quarterly totals, run manifests, diff
src/snapshot_ledger/cli.py       argparse front end
docs/index.html                  static page with the demo output
examples/                        input files and demo.sh
scripts/mutation_check.py        breaks the code on purpose to test the tests
tests/
```
