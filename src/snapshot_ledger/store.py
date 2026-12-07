"""Versioned, append-only store: SQLite for metadata and values, a folder for raw files."""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import os
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

SCHEMA = """
CREATE TABLE IF NOT EXISTS releases (
    id           INTEGER PRIMARY KEY,
    dataset      TEXT    NOT NULL,
    period       TEXT    NOT NULL,
    version      INTEGER NOT NULL,
    sha256       TEXT    NOT NULL,
    raw_path     TEXT    NOT NULL,
    covers_from  TEXT    NOT NULL,
    covers_to    TEXT    NOT NULL,
    published_at TEXT    NOT NULL,
    UNIQUE (dataset, period, version)
);
CREATE TABLE IF NOT EXISTS observations (
    release_id INTEGER NOT NULL REFERENCES releases(id),
    region     TEXT    NOT NULL,
    value      TEXT    NOT NULL,
    PRIMARY KEY (release_id, region)
);
CREATE TABLE IF NOT EXISTS coverage (
    release_id INTEGER NOT NULL REFERENCES releases(id),
    region     TEXT    NOT NULL,
    status     TEXT    NOT NULL CHECK (status IN ('present', 'missing')),
    PRIMARY KEY (release_id, region)
);
CREATE VIEW IF NOT EXISTS current_releases AS
    SELECT r.* FROM releases r
    WHERE r.version = (SELECT MAX(version) FROM releases
                       WHERE dataset = r.dataset AND period = r.period);
"""

# Rows are never edited or deleted; a republish is a new version.
for _t in ("releases", "observations", "coverage"):
    SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS {_t}_no_update BEFORE UPDATE ON {_t}
BEGIN SELECT RAISE(ABORT, '{_t} is append-only'); END;
CREATE TRIGGER IF NOT EXISTS {_t}_no_delete BEFORE DELETE ON {_t}
BEGIN SELECT RAISE(ABORT, '{_t} is append-only'); END;
"""

_LIST_ALL = "SELECT * FROM releases WHERE (?1 IS NULL OR dataset=?1) ORDER BY dataset, period, version"
_LIST_CURRENT = (
    "SELECT * FROM current_releases WHERE (?1 IS NULL OR dataset=?1) ORDER BY dataset, period, version"
)
_PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
# Dataset names become folder names, so they get a strict allowlist.
_DATASET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Plain ASCII decimals only. Decimal() also takes "1_000", Arabic-Indic digits, "NaN" and "Infinity".
_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$", re.ASCII)
MAX_BYTES = 64 * 1024 * 1024  # one monthly file is read into memory whole
MAX_REGION_LEN = 100
MAX_EXPONENT = 30  # accepted magnitudes: 1e-30 .. 1e30, plus zero


class LedgerError(Exception):
    """Bad input or a store that no longer matches what was recorded."""


@dataclass(frozen=True)
class Release:
    id: int
    dataset: str
    period: str
    version: int
    sha256: str
    raw_path: str
    covers_from: str
    covers_to: str
    published_at: str

    def key(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "dataset": self.dataset,
            "period": self.period,
            "version": self.version,
            "sha256": self.sha256,
        }


def check_dataset(name: str) -> str:
    if not _DATASET.fullmatch(name):
        raise LedgerError(
            f"bad dataset name {name!r}: use 1-64 letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return name


def check_period(p: str) -> str:
    if not _PERIOD.fullmatch(p):
        raise LedgerError(f"bad period {p!r}, expected YYYY-MM")
    return p


def month_range(start: str, end: str) -> list[str]:
    check_period(start), check_period(end)
    if start > end:
        raise LedgerError(f"coverage {start}..{end} runs backwards")
    y, m = int(start[:4]), int(start[5:])
    out = []
    while f"{y:04d}-{m:02d}" <= end:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def parse_covers(text: str) -> list[str]:
    start, _, end = text.partition("..")
    return month_range(start, end or start)


def utc_stamp(value: str | None = None) -> str:
    """Normalise to second-resolution UTC so plain string comparison orders correctly."""
    if value is None:
        dt = datetime.now(timezone.utc)
    else:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise LedgerError(f"bad timestamp {value!r}") from None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_csv(data: bytes, periods: list[str]) -> dict[str, dict[str, Decimal | None]]:
    """period -> region -> value; None means the file listed the region with no value."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise LedgerError(f"file is not valid UTF-8: {e}") from None
    out: dict[str, dict[str, Decimal | None]] = {p: {} for p in periods}
    try:
        _fill(csv.DictReader(io.StringIO(text)), out)
    except csv.Error as e:
        raise LedgerError(f"unreadable CSV: {e}") from None
    return out


def _fill(reader: csv.DictReader[str], out: dict[str, dict[str, Decimal | None]]) -> None:
    if set(reader.fieldnames or []) < {"period", "region", "value"}:
        raise LedgerError("header must contain period, region, value")
    for n, row in enumerate(reader, start=2):
        if None in row or None in row.values():
            raise LedgerError(f"line {n}: wrong number of columns")
        period, raw = row["period"].strip(), row["value"].strip()
        region = unicodedata.normalize("NFC", row["region"].strip())
        if period not in out:
            raise LedgerError(f"line {n}: period {period!r} is outside the declared coverage")
        if not region:
            raise LedgerError(f"line {n}: empty region")
        if len(region) > MAX_REGION_LEN or not region.isprintable():
            raise LedgerError(f"line {n}: region label is too long or has control or invisible characters")
        if region in out[period]:
            raise LedgerError(f"line {n}: duplicate {region!r} in {period}")
        if raw == "":
            out[period][region] = None
            continue
        if not _NUMBER.fullmatch(raw):
            raise LedgerError(f"line {n}: {raw!r} is not a plain decimal number")
        try:
            value = Decimal(raw)
        except InvalidOperation:
            raise LedgerError(f"line {n}: {raw!r} is not a number") from None
        if value == 0:
            value = Decimal(0)
        elif not -MAX_EXPONENT <= value.adjusted() <= MAX_EXPONENT:
            raise LedgerError(f"line {n}: {raw!r} is outside 1e-{MAX_EXPONENT}..1e{MAX_EXPONENT}")
        out[period][region] = value


class Store:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        (self.root / "raw").mkdir(parents=True, exist_ok=True)
        # isolation_level=None: transactions are explicit (see _write_txn), never implicit.
        self.db = sqlite3.connect(self.root / "ledger.db", timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    @contextlib.contextmanager
    def _write_txn(self) -> Iterator[None]:
        """One writer at a time. BEGIN IMMEDIATE takes the write lock up front, so the
        'does this file exist' check and the version numbers cannot go stale mid-ingest."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def _write_raw(self, path: Path, data: bytes, digest: str) -> None:
        """Keep the raw file under its hash. An existing file is trusted only if it matches."""
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    # ---- writing -------------------------------------------------------

    def ingest(
        self,
        path: str | Path,
        dataset: str,
        covers: str,
        expect: tuple[str, ...] = (),
        published_at: str | None = None,
    ) -> list[Release]:
        """Record one file as one release per period it covers.

        Returns the new releases, or [] when this exact file was already ingested.
        """
        check_dataset(dataset)
        periods = parse_covers(covers)
        stamp = utc_stamp(published_at)
        path = Path(path)
        if path.stat().st_size > MAX_BYTES:
            raise LedgerError(f"{path.name} is larger than {MAX_BYTES} bytes")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        parsed = _parse_csv(data, periods)  # validate everything before taking the lock
        raw = self.root / "raw" / dataset / f"{digest}.csv"

        created = []
        with self._write_txn():
            if self.db.execute(
                "SELECT 1 FROM releases WHERE dataset=? AND sha256=?", (dataset, digest)
            ).fetchone():
                return []
            universe = set(expect) | {r for p in parsed.values() for r in p}
            universe |= {
                r["region"]
                for r in self.db.execute(
                    "SELECT DISTINCT c.region FROM coverage c JOIN releases r ON r.id=c.release_id "
                    "WHERE r.dataset=?",
                    (dataset,),
                )
            }
            raw_rel = raw.relative_to(self.root).as_posix()
            for period in periods:
                version = (
                    (
                        self.db.execute(
                            "SELECT COALESCE(MAX(version),0) FROM releases WHERE dataset=? AND period=?",
                            (dataset, period),
                        ).fetchone()[0]
                    )
                    + 1
                )
                cur = self.db.execute(
                    "INSERT INTO releases(dataset,period,version,sha256,raw_path,covers_from,"
                    "covers_to,published_at) VALUES (?,?,?,?,?,?,?,?)",
                    (dataset, period, version, digest, raw_rel, periods[0], periods[-1], stamp),
                )
                rid = cast(int, cur.lastrowid)
                rows = parsed[period]
                for region in sorted(universe):
                    value = rows.get(region)
                    if value is None:
                        self.db.execute("INSERT INTO coverage VALUES (?,?,'missing')", (rid, region))
                    else:
                        self.db.execute("INSERT INTO observations VALUES (?,?,?)", (rid, region, str(value)))
                        self.db.execute("INSERT INTO coverage VALUES (?,?,'present')", (rid, region))
                created.append(rid)
            # Last step before COMMIT: if the raw file cannot be written, nothing is recorded.
            self._write_raw(raw, data, digest)
        return [self.release(r) for r in created]

    # ---- reading -------------------------------------------------------

    def release(self, rid: int) -> Release:
        row = self.db.execute("SELECT * FROM releases WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise LedgerError(f"no release with id {rid}")
        return Release(**dict(row))

    def find(self, dataset: str, period: str, version: int) -> Release:
        row = self.db.execute(
            "SELECT * FROM releases WHERE dataset=? AND period=? AND version=?", (dataset, period, version)
        ).fetchone()
        if row is None:
            raise LedgerError(f"no release {dataset} {period} v{version}")
        return Release(**dict(row))

    def releases(self, dataset: str | None = None, current: bool = False) -> list[Release]:
        rows = self.db.execute(_LIST_CURRENT if current else _LIST_ALL, (dataset,))
        return [Release(**dict(r)) for r in rows]

    def as_of(self, dataset: str, when: str) -> list[Release]:
        """Latest version of each period among releases published at or before `when`."""
        stamp = utc_stamp(when)
        rows = self.db.execute(
            "SELECT * FROM releases r WHERE dataset=? AND published_at<=? AND version="
            "(SELECT MAX(version) FROM releases WHERE dataset=r.dataset AND period=r.period "
            " AND published_at<=?) ORDER BY period",
            (dataset, stamp, stamp),
        )
        return [Release(**dict(r)) for r in rows]

    def values(self, rid: int) -> dict[str, Decimal]:
        rows = self.db.execute("SELECT region, value FROM observations WHERE release_id=?", (rid,))
        return {r["region"]: Decimal(r["value"]) for r in rows}

    def missing(self, rid: int) -> list[str]:
        rows = self.db.execute(
            "SELECT region FROM coverage WHERE release_id=? AND status='missing' ORDER BY region", (rid,)
        )
        return [r["region"] for r in rows]

    def verify(self, rel: Release) -> None:
        """Re-hash the raw file; a mismatch means it was changed after ingest."""
        path = (self.root / rel.raw_path).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise LedgerError(f"raw path of release {rel.id} points outside the store")
        if not path.exists():
            raise LedgerError(f"raw file for release {rel.id} is gone: {rel.raw_path}")
        if hashlib.sha256(path.read_bytes()).hexdigest() != rel.sha256:
            raise LedgerError(f"raw file for release {rel.id} no longer matches its sha256")
