import json
from decimal import Decimal

import pytest

from snapshot_ledger import analysis
from snapshot_ledger.store import LedgerError


def jan(a="10", b="20", c="30"):
    return [("2026-01", "a", a), ("2026-01", "b", b), ("2026-01", "c", c)]


@pytest.mark.parametrize(
    "q, first, last",
    [
        ("2026-Q1", "2026-01", "2026-03"),
        ("2026-Q2", "2026-04", "2026-06"),
        ("2026-Q3", "2026-07", "2026-09"),
        ("2026-Q4", "2026-10", "2026-12"),
    ],
)
def test_quarter_periods(q, first, last):
    got = analysis.quarter_periods(q)
    assert (got[0], got[-1], len(got)) == (first, last, 3)


@pytest.mark.parametrize("q", ["2026-Q0", "2026-Q5", "2026Q1", "Q1", "2026-q1"])
def test_bad_quarter(q):
    with pytest.raises(LedgerError):
        analysis.quarter_periods(q)


def q1_store(store, write):
    store.ingest(write("jan.csv", jan()), "d", "2026-01", published_at="2026-02-01T00:00:00Z")
    store.ingest(
        write(
            "fm.csv",
            [
                ("2026-02", "a", "1"),
                ("2026-02", "b", "2"),
                ("2026-02", "c", "3"),
                ("2026-03", "a", "100"),
                ("2026-03", "b", "200"),
            ],
        ),
        "d",
        "2026-02..2026-03",
        published_at="2026-04-01T00:00:00Z",
    )


def test_totals_sum_present_values_and_report_gaps(store, write):
    q1_store(store, write)
    rels = analysis.select_releases(store, "d", "2026-Q1", None)
    res = analysis.quarterly_totals(store, rels, "2026-Q1")
    assert res["regions"] == {
        "a": {"total": "111", "months_present": 3},
        "b": {"total": "222", "months_present": 3},
        "c": {"total": "33", "months_present": 2},
    }  # c is not 33 + 0 over 3 months
    assert res["missing"] == [{"period": "2026-03", "region": "c"}]
    assert res["missing_periods"] == []


def test_selection_and_manifest_hold_only_the_quarters_releases(store, write):
    store.ingest(write("jan.csv", jan()), "d", "2026-01")
    store.ingest(write("apr.csv", [("2026-04", "a", "5")]), "d", "2026-04")
    for as_of in (None, "2030-01-01T00:00:00Z"):
        rels = analysis.select_releases(store, "d", "2026-Q1", as_of)
        assert [r.period for r in rels] == ["2026-01"]
        assert len(analysis.run_manifest("d", "2026-Q1", rels, as_of)["releases"]) == 1


def test_a_month_with_no_release_is_listed_not_assumed_zero(store, write):
    store.ingest(write("jan.csv", jan()), "d", "2026-01")
    res = analysis.quarterly_totals(store, analysis.select_releases(store, "d", "2026-Q1", None), "2026-Q1")
    assert res["missing_periods"] == ["2026-02", "2026-03"]
    assert res["regions"]["a"]["months_present"] == 1


def test_releases_outside_the_quarter_are_ignored(store, write):
    store.ingest(write("apr.csv", [("2026-04", "a", "5")]), "d", "2026-04")
    res = analysis.quarterly_totals(store, analysis.select_releases(store, "d", "2026-Q1", None), "2026-Q1")
    assert res["regions"] == {} and len(res["missing_periods"]) == 3


def test_rerun_from_manifest_gives_identical_numbers_after_a_republish(store, write, tmp_path):
    q1_store(store, write)
    rels = analysis.select_releases(store, "d", "2026-Q1", None)
    before = analysis.quarterly_totals(store, rels, "2026-Q1")
    manifest = tmp_path / "run.json"
    manifest.write_text(json.dumps(analysis.run_manifest("d", "2026-Q1", rels, None)))

    store.ingest(write("jan2.csv", jan(a="9999")), "d", "2026-01", published_at="2026-05-01T00:00:00Z")
    now = analysis.quarterly_totals(store, analysis.select_releases(store, "d", "2026-Q1", None), "2026-Q1")
    assert now["regions"]["a"]["total"] != before["regions"]["a"]["total"]  # the republish is visible
    assert analysis.rerun(store, manifest) == before  # but the old run is not


def test_a_late_release_cannot_fill_a_gap_in_a_rerun(store, write, tmp_path):
    store.ingest(write("jan.csv", jan()), "d", "2026-01")
    rels = analysis.select_releases(store, "d", "2026-Q1", None)
    manifest = tmp_path / "run.json"
    manifest.write_text(json.dumps(analysis.run_manifest("d", "2026-Q1", rels, None)))
    before = analysis.quarterly_totals(store, rels, "2026-Q1")
    store.ingest(write("feb.csv", [("2026-02", "a", "7")]), "d", "2026-02")
    assert analysis.rerun(store, manifest) == before
    assert analysis.rerun(store, manifest)["missing_periods"] == ["2026-02", "2026-03"]


def test_as_of_selection_matches_what_was_current_then(store, write):
    q1_store(store, write)
    store.ingest(write("jan2.csv", jan(a="500")), "d", "2026-01", published_at="2026-05-01T00:00:00Z")
    then = analysis.quarterly_totals(
        store, analysis.select_releases(store, "d", "2026-Q1", "2026-04-15T00:00:00Z"), "2026-Q1"
    )
    assert then["regions"]["a"]["total"] == "111"
    cur = analysis.quarterly_totals(store, analysis.select_releases(store, "d", "2026-Q1", None), "2026-Q1")
    assert cur["regions"]["a"]["total"] == "601"
    early = analysis.select_releases(store, "d", "2026-Q1", "2026-03-01T00:00:00Z")
    assert [r.period for r in early] == ["2026-01"]


def test_result_hash_changes_when_any_number_changes(store, write):
    store.ingest(write("a.csv", jan()), "d1", "2026-01")
    store.ingest(write("b.csv", jan(c="31")), "d2", "2026-01")
    h = [
        analysis.quarterly_totals(store, analysis.select_releases(store, d, "2026-Q1", None), "2026-Q1")[
            "result_sha256"
        ]
        for d in ("d1", "d2")
    ]
    assert h[0] != h[1]


def test_rerun_refuses_when_the_store_no_longer_matches(store, write, tmp_path):
    (rel,) = store.ingest(write("jan.csv", jan()), "d", "2026-01")
    good = analysis.run_manifest("d", "2026-Q1", [rel], None)
    path = tmp_path / "run.json"

    path.write_text(json.dumps(good))
    assert analysis.rerun(store, path)["regions"]

    bad = json.loads(json.dumps(good))
    bad["releases"][0]["sha256"] = "0" * 64
    path.write_text(json.dumps(bad))
    with pytest.raises(LedgerError, match="no longer matches the manifest"):
        analysis.rerun(store, path)

    bad = json.loads(json.dumps(good))
    bad["releases"][0]["id"] = 404
    path.write_text(json.dumps(bad))
    with pytest.raises(LedgerError, match="no release"):
        analysis.rerun(store, path)

    path.write_text(json.dumps(good))
    (store.root / rel.raw_path).write_text("tampered")
    with pytest.raises(LedgerError, match="sha256"):
        analysis.rerun(store, path)


def test_rerun_rejects_an_unknown_analysis(store, tmp_path):
    path = tmp_path / "run.json"
    path.write_text(
        json.dumps({"analysis": "other", "params": {"dataset": "d", "quarter": "2026-Q1"}, "releases": []})
    )
    with pytest.raises(LedgerError, match="unknown analysis"):
        analysis.rerun(store, path)


# ---- diff --------------------------------------------------------------


def two_versions(store, write, **v2):
    store.ingest(write("v1.csv", jan(a="100", b="0", c="50")), "d", "2026-01")
    rows = [("2026-01", r, v) for r, v in v2.items()]
    store.ingest(write("v2.csv", rows), "d", "2026-01")


def by_region(res):
    return {c["region"]: c for c in res["changes"]}


def test_diff_flags_changes_over_the_threshold_only(store, write):
    two_versions(store, write, a="110", b="0", c="60")  # a: +10% exactly, c: +20%
    res = analysis.diff_versions(store, "d", "2026-01", 1, 2, warn_pct=10)
    ch = by_region(res)
    assert ch["a"]["pct"] == 10.0 and ch["a"]["warn"] is False  # boundary: not above
    assert ch["c"]["pct"] == 20.0 and ch["c"]["warn"] is True
    assert "b" not in ch  # unchanged
    assert res["warnings"] == 1
    assert (res["total_from"], res["total_to"]) == ("150", "170")


def test_threshold_is_configurable_and_sign_does_not_matter(store, write):
    two_versions(store, write, a="85", b="0", c="50")  # a: -15%
    assert by_region(analysis.diff_versions(store, "d", "2026-01", 1, 2, 10))["a"]["warn"] is True
    assert by_region(analysis.diff_versions(store, "d", "2026-01", 1, 2, 20))["a"]["warn"] is False


def test_change_from_zero_has_no_percentage_but_warns(store, write):
    two_versions(store, write, a="100", b="5", c="50")
    row = by_region(analysis.diff_versions(store, "d", "2026-01", 1, 2))["b"]
    assert (row["pct"], row["warn"], row["delta"]) == (None, True, "5")


def test_value_turning_missing_warns_and_missing_turning_present_does_not(store, write):
    two_versions(store, write, a="100", b="0")  # c absent in v2 -> missing
    store.ingest(
        write("v3.csv", [("2026-01", "c", "50"), ("2026-01", "b", "0"), ("2026-01", "a", "100")]),
        "d",
        "2026-01",
    )
    lost = by_region(analysis.diff_versions(store, "d", "2026-01", 1, 2))["c"]
    assert (lost["kind"], lost["warn"], lost["new"]) == ("became_missing", True, None)
    back = by_region(analysis.diff_versions(store, "d", "2026-01", 2, 3))["c"]
    assert (back["kind"], back["warn"], back["old"]) == ("became_present", False, None)


def test_a_new_region_is_reported_as_added(store, write):
    two_versions(store, write, a="100", b="0", c="50", z="7")
    row = by_region(analysis.diff_versions(store, "d", "2026-01", 1, 2))["z"]
    assert (row["kind"], row["warn"]) == ("added", False)


def test_identical_values_in_a_different_file_have_no_changes(store, write):
    two_versions(store, write, c="50", b="0", a="100")  # same numbers, different bytes -> new version
    res = analysis.diff_versions(store, "d", "2026-01", 1, 2)
    assert res["changes"] == [] and res["warnings"] == 0


def test_diff_against_a_version_that_does_not_exist(store, write):
    two_versions(store, write, a="1")
    with pytest.raises(LedgerError):
        analysis.diff_versions(store, "d", "2026-01", 1, 9)


def test_diff_uses_exact_decimals(store, write):
    store.ingest(write("v1.csv", [("2026-01", "a", "0.1")]), "d", "2026-01")
    store.ingest(write("v2.csv", [("2026-01", "a", "0.3")]), "d", "2026-01")
    assert by_region(analysis.diff_versions(store, "d", "2026-01", 1, 2))["a"]["delta"] == "0.2"
    assert Decimal(by_region(analysis.diff_versions(store, "d", "2026-01", 1, 2))["a"]["new"]) == Decimal(
        "0.3"
    )
