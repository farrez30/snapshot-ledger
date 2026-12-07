import json
from pathlib import Path

from snapshot_ledger.cli import main

EXAMPLES = Path(__file__).parent.parent / "examples"


def run(capsys, store, *args):
    code = main(["--store", str(store), *map(str, args)])
    out = capsys.readouterr()
    return code, out.out, out.err


def seed(capsys, store):
    run(
        capsys,
        store,
        "ingest",
        EXAMPLES / "2026-01.csv",
        "--dataset",
        "defor",
        "--covers",
        "2026-01",
        "--at",
        "2026-02-05T09:00:00Z",
    )
    run(
        capsys,
        store,
        "ingest",
        EXAMPLES / "2026-02-03.csv",
        "--dataset",
        "defor",
        "--covers",
        "2026-02..2026-03",
        "--at",
        "2026-04-06T09:00:00Z",
    )


def test_example_workflow_end_to_end(capsys, tmp_path):
    store = tmp_path / "ledger"
    seed(capsys, store)

    manifest = tmp_path / "run.json"
    code, before, _ = run(
        capsys, store, "totals", "--dataset", "defor", "--quarter", "2026-Q1", "--manifest-out", manifest
    )
    assert code == 0 and "missing: chaco in 2026-03" in before
    assert len(json.loads(manifest.read_text())["releases"]) == 3

    code, out, _ = run(
        capsys,
        store,
        "ingest",
        EXAMPLES / "2026-01-revised.csv",
        "--dataset",
        "defor",
        "--covers",
        "2026-01",
        "--at",
        "2026-05-12T09:00:00Z",
    )
    assert "2026-01 v2" in out and "missing: atlantic-east" in out

    _, now, _ = run(capsys, store, "totals", "--dataset", "defor", "--quarter", "2026-Q1")
    assert now != before
    _, again, _ = run(capsys, store, "totals", "--manifest", manifest)
    assert again == before
    _, then, _ = run(
        capsys,
        store,
        "totals",
        "--dataset",
        "defor",
        "--quarter",
        "2026-Q1",
        "--as-of",
        "2026-04-30T00:00:00Z",
    )
    assert then == before

    code, out, _ = run(
        capsys, store, "diff", "--dataset", "defor", "--period", "2026-01", "--from", 1, "--to", 2
    )
    assert code == 0 and "WARN" in out and "became_missing" in out and "north-basin" in out
    code, _, _ = run(
        capsys,
        store,
        "diff",
        "--dataset",
        "defor",
        "--period",
        "2026-01",
        "--from",
        1,
        "--to",
        2,
        "--fail-on-warn",
    )
    assert code == 1
    code, _, _ = run(
        capsys,
        store,
        "diff",
        "--dataset",
        "defor",
        "--period",
        "2026-01",
        "--from",
        1,
        "--to",
        2,
        "--warn-pct",
        1000,
    )
    assert code == 0


def test_ingesting_the_same_file_twice_says_so(capsys, tmp_path):
    seed(capsys, tmp_path / "l")
    _, out, _ = run(
        capsys,
        tmp_path / "l",
        "ingest",
        EXAMPLES / "2026-01.csv",
        "--dataset",
        "defor",
        "--covers",
        "2026-01",
    )
    assert "already ingested" in out


def test_list_shows_all_versions_or_only_current(capsys, tmp_path):
    store = tmp_path / "l"
    seed(capsys, store)
    run(
        capsys, store, "ingest", EXAMPLES / "2026-01-revised.csv", "--dataset", "defor", "--covers", "2026-01"
    )
    _, everything, _ = run(capsys, store, "list")
    _, current, _ = run(capsys, store, "list", "--current")
    assert everything.count("2026-01") == 2 and current.count("2026-01") == 1


def test_errors_exit_2_with_a_message_on_stderr(capsys, tmp_path):
    code, out, err = run(
        capsys, tmp_path / "l", "ingest", tmp_path / "nope.csv", "--dataset", "d", "--covers", "2026-01"
    )
    assert (code, out) == (2, "") and "error:" in err
    code, _, err = run(capsys, tmp_path / "l", "totals")
    assert code == 2 and "--dataset" in err
    code, _, err = run(
        capsys, tmp_path / "l", "diff", "--dataset", "d", "--period", "2026-01", "--from", 1, "--to", 2
    )
    assert code == 2 and "no release" in err


def test_totals_json_output_parses(capsys, tmp_path):
    store = tmp_path / "l"
    seed(capsys, store)
    _, out, _ = run(capsys, store, "totals", "--dataset", "defor", "--quarter", "2026-Q1", "--json")
    assert json.loads(out)["regions"]["chaco"]["months_present"] == 2
