"""Hostile and malformed input. Each test pins one finding from the security review."""

import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import JAN

from snapshot_ledger import analysis
from snapshot_ledger import store as store_mod
from snapshot_ledger.cli import main
from snapshot_ledger.store import LedgerError, Store

SRC_ROOT = Path(__file__).parent.parent / "src"


# ---- dataset names end up in a file path ---------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "../escape",
        "..",
        "a/b",
        "a\\b",
        "",
        " ",
        ".hidden",
        "x" * 65,
        "name\n",
        "na\x00me",
        "C:evil",
        "con/../x",
    ],
)
def test_dataset_names_that_could_leave_the_store_are_rejected(store, write, tmp_path, name):
    with pytest.raises(LedgerError, match="dataset name"):
        store.ingest(write("f.csv", JAN), name, "2026-01")
    assert store.releases() == []
    assert not [p for p in tmp_path.rglob("*.csv") if p.name != "f.csv"]


@pytest.mark.parametrize("name", ["forest-loss", "a", "A1", "x.y_z-9", "9lives", "x" * 64])
def test_ordinary_dataset_names_still_work(store, write, name):
    assert len(store.ingest(write("f.csv", JAN), name, "2026-01")) == 1


# ---- value parsing: Python's Decimal is more generous than a CSV should be -


@pytest.mark.parametrize(
    "raw",
    [
        "1_000",
        "١٢٣",
        "1,5",
        "0x10",
        "1e",
        "--1",
        "+-1",
        ".",
        "1.2.3",
        "1 000",
        "1e31",
        "1e-31",
        "9e999999999",
        "nan",
        "inf",
        "-Infinity",
    ],
)
def test_numbers_must_be_plain_ascii_and_in_range(store, write, raw):
    with pytest.raises(LedgerError):
        store.ingest(write("f.csv", [("2026-01", "a", raw)]), "d", "2026-01")
    assert store.releases() == []


@pytest.mark.parametrize(
    "raw, shown",
    [
        ("1e30", "1E+30"),
        ("1e-30", "1E-30"),
        ("+5", "5"),
        ("-5", "-5"),
        (".5", "0.5"),
        ("5.", "5"),
        ("007", "7"),
        ("1E2", "1E+2"),
        ("0e999999999", "0"),
    ],
)
def test_accepted_number_forms(store, write, raw, shown):
    (rel,) = store.ingest(write("f.csv", [("2026-01", "a", raw)]), "d", "2026-01")
    assert str(store.values(rel.id)["a"]) == shown


# ---- region labels are printed to terminals -------------------------------


@pytest.mark.parametrize("region", ["a\x1b[31mred", "a‮b", "a\x07", "a​b", "x" * 101, "a\x85b"])
def test_region_labels_with_control_or_invisible_characters_are_rejected(store, write, region):
    with pytest.raises(LedgerError, match="region"):
        store.ingest(write("f.csv", [("2026-01", region, "1")]), "d", "2026-01")


def test_regions_are_unicode_normalised_so_one_place_is_one_region(store, write):
    composed, decomposed = "café", "café"
    (rel,) = store.ingest(write("f.csv", [("2026-01", composed, "1")]), "d", "2026-01")
    with pytest.raises(LedgerError, match="duplicate"):
        store.ingest(
            write("g.csv", [("2026-01", composed, "1"), ("2026-01", decomposed, "2")]), "d", "2026-01"
        )
    (rel2,) = store.ingest(write("h.csv", [("2026-01", decomposed, "3")]), "d", "2026-01")
    assert list(store.values(rel2.id)) == [composed]


# ---- file level ------------------------------------------------------------


def test_a_single_oversized_field_is_a_clean_error_not_a_traceback(store, write):
    with pytest.raises(LedgerError, match="CSV"):
        store.ingest(write("f.csv", [("2026-01", "a", "1" * 200_000)]), "d", "2026-01")


def test_nul_bytes_are_rejected_cleanly(store, tmp_path):
    path = tmp_path / "n.csv"
    path.write_bytes(b"period,region,value\n2026-01,a\x00b,1\n")
    with pytest.raises(LedgerError):
        store.ingest(path, "d", "2026-01")


def test_files_over_the_size_limit_are_refused_before_reading(store, write, monkeypatch):
    path = write("f.csv", JAN)
    monkeypatch.setattr(store_mod, "MAX_BYTES", path.stat().st_size - 1)
    with pytest.raises(LedgerError, match="larger than"):
        store.ingest(path, "d", "2026-01")
    monkeypatch.setattr(store_mod, "MAX_BYTES", path.stat().st_size)
    assert len(store.ingest(path, "d", "2026-01")) == 1


def test_crlf_bom_and_quoted_fields_parse(store, tmp_path):
    path = tmp_path / "w.csv"
    path.write_bytes(b'\xef\xbb\xbfperiod,region,value\r\n2026-01,"north, basin",1.5\r\n')
    (rel,) = store.ingest(path, "d", "2026-01")
    assert store.values(rel.id) == {"north, basin": store_mod.Decimal("1.5")}


# ---- the raw folder is content addressed: whatever is there must match -----


def test_a_truncated_raw_file_left_by_a_crash_is_repaired_not_trusted(store, write):
    path = write("f.csv", JAN)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    leftover = store.root / "raw" / "d" / f"{digest}.csv"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"period,reg")  # half-written file from a crash before the commit
    (rel,) = store.ingest(path, "d", "2026-01")
    assert leftover.read_bytes() == path.read_bytes()
    store.verify(rel)
    assert not list(leftover.parent.glob("*.tmp"))


def test_raw_write_failure_rolls_the_whole_ingest_back(store, write, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(store_mod.Store, "_write_raw", boom)
    with pytest.raises(OSError):
        store.ingest(write("f.csv", JAN), "d", "2026-01")
    assert store.releases() == []
    assert store.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0


def test_verify_refuses_a_raw_path_that_points_outside_the_store(store, write, tmp_path):
    (rel,) = store.ingest(write("f.csv", JAN), "d", "2026-01")
    outside = tmp_path / "outside.csv"
    outside.write_bytes((store.root / rel.raw_path).read_bytes())
    store.db.execute("DROP TRIGGER releases_no_update")
    store.db.execute("UPDATE releases SET raw_path=?", ("../outside.csv",))
    with pytest.raises(LedgerError, match="outside the store"):
        store.verify(store.release(rel.id))


def test_foreign_keys_are_enforced(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute("INSERT INTO observations VALUES (999, 'a', '1')")


# ---- two writers ------------------------------------------------------------


def test_concurrent_republishes_get_distinct_versions(tmp_path, write):
    root = tmp_path / "shared"
    Store(root).close()
    files = [write(f"f{i}.csv", [("2026-01", "a", str(i))]) for i in range(6)]
    errors, versions = [], []

    def work(path):
        s = Store(root)
        try:
            versions.extend(r.version for r in s.ingest(path, "d", "2026-01"))
        except Exception as e:  # noqa: BLE001 - the test reports whatever happened
            errors.append(e)
        finally:
            s.close()

    threads = [threading.Thread(target=work, args=(f,)) for f in files]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert sorted(versions) == [1, 2, 3, 4, 5, 6]


def test_the_same_file_ingested_concurrently_makes_one_release(tmp_path, write):
    root = tmp_path / "shared"
    Store(root).close()
    path = write("f.csv", JAN)
    made, errors = [], []

    def work():
        s = Store(root)
        try:
            made.append(len(s.ingest(path, "d", "2026-01")))
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            s.close()

    threads = [threading.Thread(target=work) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and sorted(made) == [0, 0, 0, 0, 0, 1]


# ---- manifests are untrusted input -----------------------------------------


def good_manifest(store, write, tmp_path):
    (rel,) = store.ingest(write("jan.csv", JAN), "d", "2026-01")
    m = analysis.run_manifest("d", "2026-Q1", [rel], None)
    return rel, m


def put(tmp_path, obj):
    path = tmp_path / "m.json"
    path.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
    return path


@pytest.mark.parametrize("text", ["", "not json", "[]", "null", "42", '{"analysis": "quarterly-totals"}'])
def test_unparseable_or_incomplete_manifests_are_a_clean_error(store, tmp_path, text):
    with pytest.raises(LedgerError):
        analysis.rerun(store, put(tmp_path, text))


def test_missing_manifest_file_is_a_clean_error(store, tmp_path):
    with pytest.raises(LedgerError, match="manifest"):
        analysis.rerun(store, tmp_path / "nope.json")


def test_non_utf8_manifest_is_a_clean_error(store, tmp_path):
    path = tmp_path / "m.json"
    path.write_bytes(b"\xff\xfe{}")
    with pytest.raises(LedgerError):
        analysis.rerun(store, path)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m["releases"].append("x"),
        lambda m: m["releases"][0].update(id=True),
        lambda m: m["releases"][0].update(id="1"),
        lambda m: m["releases"][0].pop("sha256"),
        lambda m: m.update(releases={}),
        lambda m: m["params"].pop("quarter"),
        lambda m: m["params"].update(quarter=5),
        lambda m: m.pop("params"),
    ],
)
def test_wrongly_shaped_manifests_are_rejected(store, write, tmp_path, mutate):
    _, m = good_manifest(store, write, tmp_path)
    mutate(m)
    with pytest.raises(LedgerError):
        analysis.rerun(store, put(tmp_path, m))


def test_a_manifest_naming_two_versions_of_one_period_is_ambiguous(store, write, tmp_path):
    (v1,) = store.ingest(write("a.csv", JAN), "d", "2026-01")
    (v2,) = store.ingest(write("b.csv", [("2026-01", "a", "99")]), "d", "2026-01")
    m = analysis.run_manifest("d", "2026-Q1", [v1, v2], None)
    with pytest.raises(LedgerError, match="more than one"):
        analysis.rerun(store, put(tmp_path, m))


def test_a_manifest_mixing_datasets_is_rejected(store, write, tmp_path):
    (a,) = store.ingest(write("a.csv", JAN), "d", "2026-01")
    (b,) = store.ingest(write("b.csv", [("2026-02", "a", "1")]), "other", "2026-02")
    m = analysis.run_manifest("d", "2026-Q1", [a, b], None)
    with pytest.raises(LedgerError, match="dataset"):
        analysis.rerun(store, put(tmp_path, m))


def test_a_manifest_naming_a_release_outside_its_quarter_is_rejected(store, write, tmp_path):
    (rel,) = store.ingest(write("a.csv", [("2026-04", "a", "1")]), "d", "2026-04")
    m = analysis.run_manifest("d", "2026-Q1", [rel], None)
    with pytest.raises(LedgerError, match="quarter"):
        analysis.rerun(store, put(tmp_path, m))


# ---- arguments --------------------------------------------------------------


@pytest.mark.parametrize("pct", [float("nan"), float("inf"), -1.0])
def test_warn_threshold_must_be_a_finite_non_negative_number(store, write, pct):
    store.ingest(write("a.csv", JAN), "d", "2026-01")
    store.ingest(write("b.csv", [("2026-01", "a", "99")]), "d", "2026-01")
    with pytest.raises(LedgerError, match="threshold"):
        analysis.diff_versions(store, "d", "2026-01", 1, 2, pct)


def test_zero_threshold_flags_every_change(store, write):
    store.ingest(write("a.csv", [("2026-01", "a", "100")]), "d", "2026-01")
    store.ingest(write("b.csv", [("2026-01", "a", "100.01")]), "d", "2026-01")
    assert analysis.diff_versions(store, "d", "2026-01", 1, 2, 0)["warnings"] == 1


# ---- CLI: nothing should ever print a traceback -----------------------------


def test_cli_store_path_that_is_a_file_exits_2(capsys, tmp_path):
    f = tmp_path / "file"
    f.write_text("x")
    assert main(["--store", str(f), "list"]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_corrupt_database_exits_2(capsys, tmp_path):
    root = tmp_path / "s"
    (root / "raw").mkdir(parents=True)
    (root / "ledger.db").write_bytes(b"this is not sqlite" * 100)
    assert main(["--store", str(root), "list"]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_directory_given_as_input_file_exits_2(capsys, tmp_path):
    assert (
        main(
            ["--store", str(tmp_path / "s"), "ingest", str(tmp_path), "--dataset", "d", "--covers", "2026-01"]
        )
        == 2
    )
    assert "error:" in capsys.readouterr().err


def test_cli_bad_manifest_exits_2(capsys, tmp_path):
    bad = tmp_path / "m.json"
    bad.write_text("{")
    assert main(["--store", str(tmp_path / "s"), "totals", "--manifest", str(bad)]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_argument_errors_use_argparse_exit_code(capsys, tmp_path):
    with pytest.raises(SystemExit) as e:
        main(["--store", str(tmp_path / "s"), "diff", "--dataset", "d"])
    assert e.value.code == 2


def test_cli_dataset_with_path_characters_exits_2(capsys, tmp_path, write):
    f = write("f.csv", JAN)
    assert (
        main(["--store", str(tmp_path / "s"), "ingest", str(f), "--dataset", "../x", "--covers", "2026-01"])
        == 2
    )
    assert "dataset name" in capsys.readouterr().err


def test_an_exponent_too_large_for_decimal_itself_is_a_clean_error(store, write):
    with pytest.raises(LedgerError, match="not a number"):
        store.ingest(write("f.csv", [("2026-01", "a", "1e999999999999999999999")]), "d", "2026-01")


def test_a_leftover_raw_file_with_the_right_content_is_reused(store, write):
    path = write("f.csv", JAN)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    leftover = store.root / "raw" / "d" / f"{digest}.csv"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(path.read_bytes())
    (rel,) = store.ingest(path, "d", "2026-01")
    store.verify(rel)


def test_module_entry_point_runs(tmp_path):
    out = subprocess.run(
        [sys.executable, "-m", "snapshot_ledger", "--store", str(tmp_path / "s"), "list"],
        capture_output=True,
        text=True,
        check=False,
        cwd=SRC_ROOT,
        timeout=60,
    )  # noqa: S603
    assert out.returncode == 0 and "dataset" in out.stdout


def test_cli_lists_months_with_no_release_and_reports_no_changes(capsys, tmp_path, write):
    s = str(tmp_path / "s")
    a = write("a.csv", [("2026-01", "x", "1"), ("2026-01", "y", "2")])
    b = write("b.csv", [("2026-01", "y", "2"), ("2026-01", "x", "1")])  # same numbers, other bytes
    main(["--store", s, "ingest", str(a), "--dataset", "d", "--covers", "2026-01"])
    main(["--store", s, "ingest", str(b), "--dataset", "d", "--covers", "2026-01"])
    capsys.readouterr()
    assert main(["--store", s, "totals", "--dataset", "d", "--quarter", "2026-Q2"]) == 0
    assert "missing period: 2026-04 (no release)" in capsys.readouterr().out
    assert (
        main(["--store", s, "diff", "--dataset", "d", "--period", "2026-01", "--from", "1", "--to", "2"]) == 0
    )
    assert "no changes" in capsys.readouterr().out


def test_the_write_lock_is_taken_when_the_transaction_starts(store):
    # With a plain BEGIN the lock is only taken at the first write, after the idempotency check
    # has already read, and two writers can both pass that check.
    other = sqlite3.connect(store.root / "ledger.db", timeout=0, isolation_level=None)
    try:
        with store._write_txn(), pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
        other.execute("BEGIN IMMEDIATE")  # free again once the transaction has ended
        other.execute("ROLLBACK")
    finally:
        other.close()
