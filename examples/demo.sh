#!/bin/sh
# Replays the example in the README against a fresh ./ledger folder.
set -e
rm -rf ledger run-q1.json
S="snapshot-ledger"
$S ingest examples/2026-01.csv      --dataset forest-loss --covers 2026-01            --at 2026-02-05T09:00:00Z
$S ingest examples/2026-02-03.csv   --dataset forest-loss --covers 2026-02..2026-03   --at 2026-04-06T09:00:00Z
$S totals --dataset forest-loss --quarter 2026-Q1 --manifest-out run-q1.json
$S ingest examples/2026-01-revised.csv --dataset forest-loss --covers 2026-01         --at 2026-05-12T09:00:00Z
echo "--- current view, after the revision"
$S totals --dataset forest-loss --quarter 2026-Q1
echo "--- same run, replayed from its manifest"
$S totals --manifest run-q1.json
echo "--- what the revision changed"
$S diff --dataset forest-loss --period 2026-01 --from 1 --to 2
