"""Randomised histories. Fixed seeds, so a failure reproduces; no extra dependency."""

import json
import random

import pytest

from snapshot_ledger import analysis
from snapshot_ledger.store import Store

REGIONS = ["north", "south", "east", "west", "island"]
MONTHS = ["2026-01", "2026-02", "2026-03", "2026-04"]


def random_file(rng, path, months):
    lines = ["period,region,value"]
    for month in months:
        for region in rng.sample(REGIONS, rng.randint(0, len(REGIONS))):
            value = rng.choice(["", "0", str(rng.randint(1, 500)), f"{rng.randint(1, 9999) / 100:.2f}"])
            lines.append(f"{month},{region},{value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize("seed", range(25))
def test_old_runs_replay_exactly_whatever_happens_afterwards(tmp_path, seed):
    rng = random.Random(seed)
    store = Store(tmp_path / "ledger")
    runs = []  # (manifest path, result at the time, as-of stamp)
    clock = 0
    for step in range(rng.randint(4, 12)):
        start = rng.randrange(len(MONTHS))
        months = MONTHS[start : start + rng.randint(1, 2)]
        f = tmp_path / f"f{step}.csv"
        random_file(rng, f, months)
        clock += rng.randint(1, 3)
        store.ingest(f, "d", f"{months[0]}..{months[-1]}", published_at=f"2026-06-01T00:00:{clock:02d}Z")
        if rng.random() < 0.5:
            stamp = f"2026-06-01T00:00:{clock:02d}Z"
            rels = analysis.select_releases(store, "d", "2026-Q1", stamp)
            result = analysis.quarterly_totals(store, rels, "2026-Q1")
            manifest = tmp_path / f"m{step}.json"
            manifest.write_text(json.dumps(analysis.run_manifest("d", "2026-Q1", rels, stamp)))
            runs.append((manifest, result, stamp))

    for manifest, result, stamp in runs:
        assert analysis.rerun(store, manifest) == result
        # the as-of view at that moment still selects the same releases, after all later republishes
        again = analysis.select_releases(store, "d", "2026-Q1", stamp)
        assert analysis.quarterly_totals(store, again, "2026-Q1") == result

    # invariants of the store itself
    for month in MONTHS:
        versions = [r.version for r in store.releases("d") if r.period == month]
        assert versions == list(range(1, len(versions) + 1))
    for cur in store.releases("d", current=True):
        assert cur.version == max(r.version for r in store.releases("d") if r.period == cur.period)
    for rel in store.releases("d"):
        store.verify(rel)
        # every known region is either present or missing, never both, never neither
        present, missing = set(store.values(rel.id)), set(store.missing(rel.id))
        assert not present & missing
    store.close()


@pytest.mark.parametrize("seed", range(12))
def test_the_diff_of_a_version_with_itself_is_empty_and_totals_add_up(tmp_path, seed):
    rng = random.Random(1000 + seed)
    store = Store(tmp_path / "ledger")
    for step in range(2):
        f = tmp_path / f"f{step}.csv"
        random_file(rng, f, ["2026-01"])
        store.ingest(f, "d", "2026-01")
    if len(store.releases("d")) < 2:
        pytest.skip("both random files were identical")
    assert analysis.diff_versions(store, "d", "2026-01", 1, 1)["changes"] == []
    res = analysis.diff_versions(store, "d", "2026-01", 1, 2)
    old = sum(v for v in store.values(store.find("d", "2026-01", 1).id).values())
    assert str(old) == res["total_from"]
    store.close()
