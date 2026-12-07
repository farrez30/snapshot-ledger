"""Break the code one way at a time and check that the test suite notices.

    python scripts/mutation_check.py          # about 15 minutes; the slow random-history tests are skipped
    python scripts/mutation_check.py --all    # run every test for every mutant (much slower)

Each mutant is a literal text replacement in one source file. The original file is restored after
each run and again on exit, even on Ctrl-C. A mutant counts as caught when pytest fails or hangs.
A pattern that no longer matches the source counts as a failure, so the list cannot silently rot.
Exit code 0 only if every mutant was caught.
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "snapshot_ledger"

# (file, what is broken, old text, new text)
MUTANTS = [
    (
        "store.py",
        "same file ingested again creates a new version",
        '"SELECT 1 FROM releases WHERE dataset=? AND sha256=?"',
        '"SELECT 1 FROM releases WHERE 0 AND dataset=? AND sha256=?"',
    ),
    (
        "store.py",
        "missing region stored as zero",
        "self.db.execute(\"INSERT INTO coverage VALUES (?,?,'missing')\", (rid, region))",
        "self.db.execute(\"INSERT INTO observations VALUES (?,?,'0')\", (rid, region))",
    ),
    (
        "store.py",
        "append-only triggers removed",
        'for _t in ("releases", "observations", "coverage"):',
        "for _t in ():",
    ),
    (
        "store.py",
        "as-of excludes a release published exactly at the time",
        "published_at<=?",
        "published_at<?",
    ),
    (
        "store.py",
        "current view picks the oldest version",
        "SELECT MAX(version) FROM releases\n                       WHERE dataset = r.dataset",
        "SELECT MIN(version) FROM releases\n                       WHERE dataset = r.dataset",
    ),
    (
        "store.py",
        "regions from earlier releases forgotten",
        'JOIN releases r ON r.id=c.release_id "',
        'JOIN releases r ON r.id=c.release_id AND 0 "',
    ),
    ("store.py", "values parsed through float", "value = Decimal(raw)", "value = Decimal(float(raw))"),
    ("store.py", "year rollover broken", "(y + 1, 1) if m == 12", "(y + 1, 1) if m == 13"),
    ("store.py", "period outside declared coverage accepted", "if period not in out:", "if False:"),
    ("store.py", "duplicate region accepted", "if region in out[period]:", "if False:"),
    (
        "store.py",
        "raw file checksum not verified",
        "if hashlib.sha256(path.read_bytes()).hexdigest() != rel.sha256:",
        "if False:",
    ),
    (
        "store.py",
        "blank value treated as zero",
        'if raw == "":\n            out[period][region] = None',
        'if raw == "":\n            out[period][region] = Decimal(0)',
    ),
    (
        "store.py",
        "next version computed from the wrong value",
        "SELECT COALESCE(MAX(version),0)",
        "SELECT COALESCE(MIN(version),0)",
    ),
    ("store.py", "dataset name not validated (path traversal)", "check_dataset(dataset)", "pass"),
    ("store.py", "dataset regex accepts a trailing newline", "_DATASET.fullmatch(", "_DATASET.match("),
    ("store.py", "period regex accepts a trailing newline", "_PERIOD.fullmatch(", "_PERIOD.match("),
    ("store.py", "number format not enforced", "if not _NUMBER.fullmatch(raw):", "if False:"),
    (
        "store.py",
        "huge exponents accepted",
        "elif not -MAX_EXPONENT <= value.adjusted() <= MAX_EXPONENT:",
        "elif False:",
    ),
    ("store.py", "control characters allowed in region labels", "or not region.isprintable()", "or False"),
    (
        "store.py",
        "regions not unicode-normalised",
        'unicodedata.normalize("NFC", row["region"].strip())',
        'row["region"].strip()',
    ),
    ("store.py", "csv.Error escapes as a traceback", "except csv.Error as e:", "except KeyError as e:"),
    ("store.py", "file size limit ignored", "if path.stat().st_size > MAX_BYTES:", "if False:"),
    ("store.py", "writers not serialised", '"BEGIN IMMEDIATE"', '"BEGIN"'),
    (
        "store.py",
        "existing raw file trusted without hashing",
        "if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:",
        "if path.exists():",
    ),
    ("store.py", "foreign keys off", "PRAGMA foreign_keys=ON", "PRAGMA foreign_keys=OFF"),
    (
        "store.py",
        "raw path containment unchecked",
        "if not path.is_relative_to(self.root.resolve()):",
        "if False:",
    ),
    ("store.py", "failed ingest not rolled back", 'self.db.execute("ROLLBACK")', "pass"),
    (
        "analysis.py",
        "threshold boundary: exactly at the threshold warns",
        "abs(pct) > Decimal(str(warn_pct))",
        "abs(pct) >= Decimal(str(warn_pct))",
    ),
    (
        "analysis.py",
        "months_present counts the whole quarter",
        '"months_present": months[g]',
        '"months_present": 3',
    ),
    (
        "analysis.py",
        "manifest does not verify raw files",
        "        store.verify(rel)\n        releases.append(rel)",
        "        releases.append(rel)",
    ),
    ("analysis.py", "manifest does not check release keys", "if rel.key() != key:", "if False:"),
    (
        "analysis.py",
        "rerun reads the current view instead of the manifest",
        'return quarterly_totals(store, releases, manifest["params"]["quarter"])',
        'return quarterly_totals(store, select_releases(store, manifest["params"]["dataset"], '
        'manifest["params"]["quarter"], None), manifest["params"]["quarter"])',
    ),
    ("analysis.py", "Q2 starts in the wrong month", "first = (q - 1) * 3 + 1", "first = q * 3"),
    (
        "analysis.py",
        "change from zero stops warning",
        'row["pct"], row["warn"] = None, True',
        'row["pct"], row["warn"] = None, False',
    ),
    (
        "analysis.py",
        "value turning missing stops warning",
        'row["kind"] = "became_missing"  # ingest keeps every known region in coverage\n            row["warn"] = True',
        'row["kind"] = "became_missing"\n            row["warn"] = False',
    ),
    (
        "analysis.py",
        "releases outside the quarter used",
        "return [r for r in chosen if r.period in periods]",
        "return list(chosen)",
    ),
    (
        "analysis.py",
        "result hash ignores the numbers",
        'result["result_sha256"] = _digest(result)',
        'result["result_sha256"] = _digest({})',
    ),
    ("analysis.py", "manifest dataset not checked", "if rel.dataset != dataset:", "if False:"),
    ("analysis.py", "manifest quarter not checked", "if rel.period not in periods:", "if False:"),
    (
        "analysis.py",
        "two versions of a period allowed in a manifest",
        "if len({r.period for r in releases}) != len(releases):",
        "if False:",
    ),
    ("analysis.py", "boolean accepted as release id", " and not isinstance(key.get(k), bool)", ""),
    ("analysis.py", "NaN threshold accepted", "if not math.isfinite(warn_pct) or warn_pct < 0:", "if False:"),
    (
        "analysis.py",
        "manifest read errors escape",
        "except (OSError, ValueError) as e:",
        "except KeyError as e:",
    ),
    (
        "cli.py",
        "OS and database errors escape as tracebacks",
        "except (LedgerError, OSError, sqlite3.Error) as e:",
        "except (LedgerError) as e:",
    ),
    (
        "cli.py",
        "--fail-on-warn never fails",
        'return 1 if args.fail_on_warn and res["warnings"] else 0',
        "return 0",
    ),
    ("cli.py", "errors exit with 1", "return 2", "return 1"),
]


def main() -> int:
    pytest_args = [sys.executable, "-m", "pytest", "-x", "-q"]
    if "--all" not in sys.argv:
        pytest_args.append("--ignore=tests/test_properties.py")
    backup = Path(tempfile.mkdtemp(prefix="mutation-backup-"))
    shutil.copytree(SRC, backup / "src")
    survivors = []
    try:
        for name, what, old, new in MUTANTS:
            original = (backup / "src" / name).read_text(encoding="utf-8")
            if old not in original:
                print(f"NO MATCH  {name:12} {what}")
                survivors.append(what)
                continue
            (SRC / name).write_text(original.replace(old, new), encoding="utf-8")
            try:
                run = subprocess.run(pytest_args, cwd=ROOT, capture_output=True, text=True, timeout=300)
                caught, note = run.returncode != 0, (run.stdout.strip().splitlines() or [""])[-1]
            except subprocess.TimeoutExpired:
                caught, note = True, "hang counts as caught"
            finally:
                shutil.copy(backup / "src" / name, SRC / name)
            print(f"{'caught  ' if caught else 'SURVIVED'}  {name:12} {what}  | {note}", flush=True)
            if not caught:
                survivors.append(what)
    finally:
        for f in (backup / "src").glob("*.py"):
            shutil.copy(f, SRC / f.name)
        shutil.rmtree(backup, ignore_errors=True)
    print(f"\n{len(MUTANTS) - len(survivors)}/{len(MUTANTS)} mutants caught", end="")
    print(f"; not caught: {survivors}" if survivors else "")
    return 1 if survivors else 0


if __name__ == "__main__":
    raise SystemExit(main())
