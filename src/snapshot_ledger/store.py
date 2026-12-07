"""Versioned, append-only store: SQLite for metadata and values, a folder for raw files."""
from __future__ import annotations

import csv
import hashlib
import io
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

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

_PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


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

    def key(self) -> dict:
        return {"id": self.id, "dataset": self.dataset, "period": self.period,
                "version": self.version, "sha256": self.sha256}


def check_period(p: str) -> str:
    if not _PERIOD.match(p):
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
    reader = csv.DictReader(io.StringIO(text))
    if set(reader.fieldnames or []) < {"period", "region", "value"}:
        raise LedgerError("header must contain period, region, value")
    out: dict[str, dict[str, Decimal | None]] = {p: {} for p in periods}
    for n, row in enumerate(reader, start=2):
        if None in row or None in row.values():
            raise LedgerError(f"line {n}: wrong number of columns")
        period, region, raw = row["period"].strip(), row["region"].strip(), row["value"].strip()
        if period not in out:
            raise LedgerError(f"line {n}: period {period!r} is outside the declared coverage")
        if not region:
            raise LedgerError(f"line {n}: empty region")
        if region in out[period]:
            raise LedgerError(f"line {n}: duplicate {region!r} in {period}")
        if raw == "":
            out[period][region] = None
            continue
        try:
            value = Decimal(raw)
        except InvalidOperation:
            raise LedgerError(f"line {n}: {raw!r} is not a number") from None
        if not value.is_finite():
            raise LedgerError(f"line {n}: {raw!r} is not a finite number")
        out[period][region] = value
    return out


class Store:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        (self.root / "raw").mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / "ledger.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ---- writing -------------------------------------------------------

    def ingest(self, path: str | Path, dataset: str, covers: str,
               expect: tuple[str, ...] = (), published_at: str | None = None) -> list[Release]:
        """Record one file as one release per period it covers.

        Returns the new releases, or [] when this exact file was already ingested.
        """
        data = Path(path).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if self.db.execute("SELECT 1 FROM releases WHERE dataset=? AND sha256=?",
                           (dataset, digest)).fetchone():
            return []
        periods = parse_covers(covers)
        parsed = _parse_csv(data, periods)  # validate everything before touching disk
        stamp = utc_stamp(published_at)

        raw = self.root / "raw" / dataset / f"{digest}.csv"
        raw.parent.mkdir(parents=True, exist_ok=True)
        if not raw.exists():
            raw.write_bytes(data)
        raw_rel = raw.relative_to(self.root).as_posix()

        universe = set(expect) | {r for p in parsed.values() for r in p}
        universe |= {r["region"] for r in self.db.execute(
            "SELECT DISTINCT c.region FROM coverage c JOIN releases r ON r.id=c.release_id "
            "WHERE r.dataset=?", (dataset,))}

        created = []
        with self.db:
            for period in periods:
                version = (self.db.execute(
                    "SELECT COALESCE(MAX(version),0) FROM releases WHERE dataset=? AND period=?",
                    (dataset, period)).fetchone()[0]) + 1
                cur = self.db.execute(
                    "INSERT INTO releases(dataset,period,version,sha256,raw_path,covers_from,"
                    "covers_to,published_at) VALUES (?,?,?,?,?,?,?,?)",
                    (dataset, period, version, digest, raw_rel, periods[0], periods[-1], stamp))
                rid = cur.lastrowid
                rows = parsed[period]
                for region in sorted(universe):
                    value = rows.get(region)
                    if value is None:
                        self.db.execute("INSERT INTO coverage VALUES (?,?,'missing')", (rid, region))
                    else:
                        self.db.execute("INSERT INTO observations VALUES (?,?,?)",
                                        (rid, region, str(value)))
                        self.db.execute("INSERT INTO coverage VALUES (?,?,'present')", (rid, region))
                created.append(self.release(rid))
        return created

    # ---- reading -------------------------------------------------------

    def release(self, rid: int) -> Release:
        row = self.db.execute("SELECT * FROM releases WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise LedgerError(f"no release with id {rid}")
        return Release(**dict(row))

    def find(self, dataset: str, period: str, version: int) -> Release:
        row = self.db.execute("SELECT * FROM releases WHERE dataset=? AND period=? AND version=?",
                              (dataset, period, version)).fetchone()
        if row is None:
            raise LedgerError(f"no release {dataset} {period} v{version}")
        return Release(**dict(row))

    def releases(self, dataset: str | None = None, current: bool = False) -> list[Release]:
        table = "current_releases" if current else "releases"
        sql, args = f"SELECT * FROM {table}", ()
        if dataset:
            sql, args = sql + " WHERE dataset=?", (dataset,)
        rows = self.db.execute(sql + " ORDER BY dataset, period, version", args)
        return [Release(**dict(r)) for r in rows]

    def as_of(self, dataset: str, when: str) -> list[Release]:
        """Latest version of each period among releases published at or before `when`."""
        stamp = utc_stamp(when)
        rows = self.db.execute(
            "SELECT * FROM releases r WHERE dataset=? AND published_at<=? AND version="
            "(SELECT MAX(version) FROM releases WHERE dataset=r.dataset AND period=r.period "
            " AND published_at<=?) ORDER BY period", (dataset, stamp, stamp))
        return [Release(**dict(r)) for r in rows]

    def values(self, rid: int) -> dict[str, Decimal]:
        rows = self.db.execute("SELECT region, value FROM observations WHERE release_id=?", (rid,))
        return {r["region"]: Decimal(r["value"]) for r in rows}

    def missing(self, rid: int) -> list[str]:
        rows = self.db.execute("SELECT region FROM coverage WHERE release_id=? AND status='missing' "
                               "ORDER BY region", (rid,))
        return [r["region"] for r in rows]

    def verify(self, rel: Release) -> None:
        """Re-hash the raw file; a mismatch means it was changed after ingest."""
        path = self.root / rel.raw_path
        if not path.exists():
            raise LedgerError(f"raw file for release {rel.id} is gone: {rel.raw_path}")
        if hashlib.sha256(path.read_bytes()).hexdigest() != rel.sha256:
            raise LedgerError(f"raw file for release {rel.id} no longer matches its sha256")
