import hashlib
import sqlite3
from decimal import Decimal

import pytest
from conftest import JAN

from snapshot_ledger.store import LedgerError, month_range, parse_covers, utc_stamp


def test_first_ingest_records_key_and_keeps_raw_file_verbatim(store, write):
    path = write("jan.csv", JAN)
    (rel,) = store.ingest(path, "defor", "2026-01")
    assert (rel.dataset, rel.period, rel.version) == ("defor", "2026-01", 1)
    assert rel.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert (store.root / rel.raw_path).read_bytes() == path.read_bytes()


def test_republish_adds_versions_and_never_touches_old_ones(store, write):
    store.ingest(write("v1.csv", JAN), "d", "2026-01")
    store.ingest(
        write("v2.csv", [("2026-01", "a", "11"), ("2026-01", "b", "20"), ("2026-01", "c", "30")]),
        "d",
        "2026-01",
    )
    store.ingest(
        write("v3.csv", [("2026-01", "a", "12"), ("2026-01", "b", "20"), ("2026-01", "c", "30")]),
        "d",
        "2026-01",
    )
    versions = [r.version for r in store.releases("d")]
    assert versions == [1, 2, 3]
    assert [store.values(store.find("d", "2026-01", v).id)["a"] for v in (1, 2, 3)] == [
        Decimal(10),
        Decimal(11),
        Decimal(12),
    ]
    assert [r.version for r in store.releases("d", current=True)] == [3]


def test_same_file_twice_is_a_noop(store, write):
    path = write("jan.csv", JAN)
    assert len(store.ingest(path, "d", "2026-01")) == 1
    assert store.ingest(path, "d", "2026-01") == []
    copy = write("copy-of-jan.csv", JAN)  # same bytes, different name
    assert store.ingest(copy, "d", "2026-01") == []
    assert len(store.releases()) == 1


def test_same_bytes_in_another_dataset_is_a_separate_release(store, write):
    path = write("jan.csv", JAN)
    store.ingest(path, "d1", "2026-01")
    assert len(store.ingest(path, "d2", "2026-01")) == 1


def test_two_month_file_splits_by_period_and_versions_move_independently(store, write):
    rows = [("2026-01", "a", "1"), ("2026-02", "a", "2")]
    first = store.ingest(write("two.csv", rows), "d", "2026-01..2026-02")
    assert [r.period for r in first] == ["2026-01", "2026-02"]
    assert first[0].sha256 == first[1].sha256
    assert {(r.covers_from, r.covers_to) for r in first} == {("2026-01", "2026-02")}
    (feb2,) = store.ingest(write("feb.csv", [("2026-02", "a", "3")]), "d", "2026-02")
    assert feb2.version == 2
    assert [(r.period, r.version) for r in store.releases("d", current=True)] == [
        ("2026-01", 1),
        ("2026-02", 2),
    ]


def test_region_absent_from_file_is_missing_not_zero(store, write):
    store.ingest(write("jan.csv", JAN), "d", "2026-01")
    (feb,) = store.ingest(write("feb.csv", [("2026-02", "a", "1"), ("2026-02", "b", "2")]), "d", "2026-02")
    assert store.missing(feb.id) == ["c"]
    assert "c" not in store.values(feb.id)


def test_blank_value_is_missing_but_zero_is_a_value(store, write):
    (rel,) = store.ingest(write("f.csv", [("2026-01", "a", ""), ("2026-01", "b", "0")]), "d", "2026-01")
    assert store.missing(rel.id) == ["a"]
    assert store.values(rel.id) == {"b": Decimal(0)}


def test_expect_marks_regions_missing_on_the_first_release(store, write):
    (rel,) = store.ingest(write("f.csv", [("2026-01", "a", "1")]), "d", "2026-01", expect=("a", "z"))
    assert store.missing(rel.id) == ["z"]


def test_empty_period_inside_declared_range_still_gets_a_release(store, write):
    store.ingest(write("jan.csv", JAN), "d", "2026-01")
    rels = store.ingest(
        write("jf.csv", [("2026-01", "a", "5"), ("2026-01", "b", "5"), ("2026-01", "c", "5")]),
        "d",
        "2026-01..2026-02",
    )
    feb = rels[1]
    assert (feb.period, store.values(feb.id)) == ("2026-02", {})
    assert store.missing(feb.id) == ["a", "b", "c"]


def test_empty_file_with_nothing_known_makes_an_empty_release(store, write):
    (rel,) = store.ingest(write("e.csv", []), "d", "2026-01")
    assert store.values(rel.id) == {} and store.missing(rel.id) == []


@pytest.mark.parametrize(
    "rows, header, msg",
    [
        ([("2026-01", "a", "abc")], "period,region,value", "plain decimal"),
        ([("2026-01", "a", "NaN")], "period,region,value", "plain decimal"),
        ([("2026-01", "a", "Infinity")], "period,region,value", "plain decimal"),
        ([("2026-01", "a", "1"), ("2026-01", "a", "2")], "period,region,value", "duplicate"),
        ([("2026-02", "a", "1")], "period,region,value", "outside the declared coverage"),
        ([("2026-01", "", "1")], "period,region,value", "empty region"),
        ([("2026-01", "a", "1")], "period,region", "header"),
        ([("2026-01", "a", "1", "extra")], "period,region,value", "columns"),
        ([("2026-01", "a")], "period,region,value", "columns"),
    ],
)
def test_corrupt_files_are_rejected_and_leave_nothing_behind(store, write, rows, header, msg):
    with pytest.raises(LedgerError, match=msg):
        store.ingest(write("bad.csv", rows, header), "d", "2026-01")
    assert store.releases() == []
    assert not list((store.root / "raw").rglob("*.csv"))


def test_file_that_is_not_utf8_is_rejected(store, tmp_path):
    path = tmp_path / "latin.csv"
    path.write_bytes(b"period,region,value\n2026-01,caf\xe9,1\n")
    with pytest.raises(LedgerError, match="UTF-8"):
        store.ingest(path, "d", "2026-01")


def test_a_failed_republish_does_not_disturb_existing_versions(store, write):
    store.ingest(write("ok.csv", JAN), "d", "2026-01")
    with pytest.raises(LedgerError):
        store.ingest(write("bad.csv", [("2026-01", "a", "x")]), "d", "2026-01")
    assert [r.version for r in store.releases("d")] == [1]


@pytest.mark.parametrize(
    "text",
    [
        "2026-13",
        "2026-1",
        "26-01",
        "2026-02..2026-01",
        "",
        "2026-01..x",
        "2026-01\n",
        "2026-01..2026-02\n",
        " 2026-01",
    ],
)
def test_bad_coverage_declarations(text):
    with pytest.raises(LedgerError):
        parse_covers(text)


def test_month_range_crosses_a_year_boundary():
    assert month_range("2025-11", "2026-02") == ["2025-11", "2025-12", "2026-01", "2026-02"]
    assert month_range("2026-05", "2026-05") == ["2026-05"]


def test_released_rows_cannot_be_updated_or_deleted(store, write):
    store.ingest(write("jan.csv", JAN), "d", "2026-01")
    for sql in (
        "UPDATE observations SET value='999'",
        "DELETE FROM observations",
        "UPDATE releases SET version=9",
        "DELETE FROM releases",
        "UPDATE coverage SET status='missing'",
        "DELETE FROM coverage",
    ):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            store.db.execute(sql)


def test_as_of_boundaries(store, write):
    store.ingest(write("v1.csv", JAN), "d", "2026-01", published_at="2026-02-01T10:00:00Z")
    store.ingest(
        write("v2.csv", [("2026-01", "a", "99"), ("2026-01", "b", "20"), ("2026-01", "c", "30")]),
        "d",
        "2026-01",
        published_at="2026-03-01T10:00:00Z",
    )

    def pick(ts):
        return [r.version for r in store.as_of("d", ts)]

    assert pick("2026-02-01T09:59:59Z") == []
    assert pick("2026-02-01T10:00:00Z") == [1]  # inclusive
    assert pick("2026-02-28T00:00:00Z") == [1]
    assert pick("2026-03-01T09:59:59Z") == [1]
    assert pick("2026-03-01T10:00:00Z") == [2]
    assert pick("2026-03-01T12:00:00+02:00") == [2]  # same instant, other offset
    assert pick("2026-03-01T11:00:00+02:00") == [1]  # 09:00 UTC


def test_timestamps_without_zone_are_utc_and_garbage_is_rejected():
    assert utc_stamp("2026-03-01T10:00:00") == "2026-03-01T10:00:00Z"
    with pytest.raises(LedgerError):
        utc_stamp("yesterday")


def test_verify_catches_a_raw_file_changed_after_ingest(store, write):
    (rel,) = store.ingest(write("jan.csv", JAN), "d", "2026-01")
    store.verify(rel)
    (store.root / rel.raw_path).write_text("tampered")
    with pytest.raises(LedgerError, match="no longer matches"):
        store.verify(rel)
    (store.root / rel.raw_path).unlink()
    with pytest.raises(LedgerError, match="gone"):
        store.verify(rel)


def test_decimals_are_stored_exactly(store, write):
    (rel,) = store.ingest(write("f.csv", [("2026-01", "a", "0.1"), ("2026-01", "b", "0.2")]), "d", "2026-01")
    assert sum(store.values(rel.id).values()) == Decimal("0.3")


def test_unknown_release_lookups_raise(store):
    with pytest.raises(LedgerError):
        store.release(1)
    with pytest.raises(LedgerError):
        store.find("d", "2026-01", 1)
