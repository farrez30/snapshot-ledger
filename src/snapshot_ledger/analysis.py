"""Analyses that record which releases they used, and a diff between two versions."""

from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from .store import LedgerError, Release, Store, month_range

_QUARTER = re.compile(r"^(\d{4})-Q([1-4])$")


def quarter_periods(quarter: str) -> list[str]:
    m = _QUARTER.match(quarter)
    if not m:
        raise LedgerError(f"bad quarter {quarter!r}, expected YYYY-Qn")
    year, q = int(m[1]), int(m[2])
    first = (q - 1) * 3 + 1
    return month_range(f"{year}-{first:02d}", f"{year}-{first + 2:02d}")


def _digest(obj: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def quarterly_totals(store: Store, releases: list[Release], quarter: str) -> dict[str, Any]:
    """Sum per region over the given releases. Missing data is reported, never summed as zero."""
    periods = quarter_periods(quarter)
    used = {r.period: r for r in releases}
    totals: dict[str, Decimal] = {}
    months: dict[str, int] = {}
    missing = []
    for period in periods:
        rel = used.get(period)
        if rel is None:
            continue
        for region, value in store.values(rel.id).items():
            totals[region] = totals.get(region, Decimal(0)) + value
            months[region] = months.get(region, 0) + 1
        missing += [{"period": period, "region": g} for g in store.missing(rel.id)]
    result = {
        "quarter": quarter,
        "regions": {g: {"total": str(totals[g]), "months_present": months[g]} for g in sorted(totals)},
        "missing": missing,
        "missing_periods": [p for p in periods if p not in used],
    }
    result["result_sha256"] = _digest(result)
    return result


def run_manifest(dataset: str, quarter: str, releases: list[Release], as_of: str | None) -> dict[str, Any]:
    return {
        "analysis": "quarterly-totals",
        "params": {"dataset": dataset, "quarter": quarter, "as_of": as_of},
        "releases": [r.key() for r in releases],
    }


def select_releases(store: Store, dataset: str, quarter: str, as_of: str | None) -> list[Release]:
    chosen = store.as_of(dataset, as_of) if as_of else store.releases(dataset, current=True)
    periods = quarter_periods(quarter)
    return [r for r in chosen if r.period in periods]


def _read_manifest(path: str | Path) -> dict[str, Any]:
    try:
        manifest: Any = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # missing file, bad UTF-8 and bad JSON all land here
        raise LedgerError(f"cannot read manifest {path}: {e}") from None
    ok = (
        isinstance(manifest, dict)
        and isinstance(manifest.get("analysis"), str)
        and isinstance(manifest.get("params"), dict)
        and isinstance(manifest["params"].get("dataset"), str)
        and isinstance(manifest["params"].get("quarter"), str)
        and isinstance(manifest.get("releases"), list)
    )
    if ok:
        for key in manifest["releases"]:
            ok = (
                ok
                and isinstance(key, dict)
                and all(
                    isinstance(key.get(k), t) and not isinstance(key.get(k), bool)
                    for k, t in (
                        ("id", int),
                        ("dataset", str),
                        ("period", str),
                        ("version", int),
                        ("sha256", str),
                    )
                )
            )
    if not ok:
        raise LedgerError(
            "manifest is malformed: expected analysis, params {dataset, quarter} "
            "and a list of releases {id, dataset, period, version, sha256}"
        )
    return cast(dict[str, Any], manifest)


def load_manifest(store: Store, path: str | Path) -> tuple[dict[str, Any], list[Release]]:
    """Resolve a manifest back to releases, refusing if the store disagrees with it."""
    manifest = _read_manifest(path)
    dataset, periods = manifest["params"]["dataset"], quarter_periods(manifest["params"]["quarter"])
    releases = []
    for key in manifest["releases"]:
        rel = store.release(key["id"])
        if rel.key() != key:
            raise LedgerError(f"release {key['id']} no longer matches the manifest")
        if rel.dataset != dataset:
            raise LedgerError(f"release {rel.id} is in dataset {rel.dataset!r}, manifest says {dataset!r}")
        if rel.period not in periods:
            raise LedgerError(f"release {rel.id} ({rel.period}) is outside the manifest's quarter")
        store.verify(rel)
        releases.append(rel)
    if len({r.period for r in releases}) != len(releases):
        raise LedgerError("manifest names more than one version of the same period")
    return manifest, releases


def rerun(store: Store, path: str | Path) -> dict[str, Any]:
    manifest, releases = load_manifest(store, path)
    if manifest["analysis"] != "quarterly-totals":
        raise LedgerError(f"unknown analysis {manifest['analysis']!r}")
    return quarterly_totals(store, releases, manifest["params"]["quarter"])


def diff_versions(
    store: Store, dataset: str, period: str, v_from: int, v_to: int, warn_pct: float = 10.0
) -> dict[str, Any]:
    """What changed between two versions of one period, flagged against `warn_pct`."""
    if not math.isfinite(warn_pct) or warn_pct < 0:
        raise LedgerError(f"threshold must be a finite number >= 0, got {warn_pct}")
    a, b = store.find(dataset, period, v_from), store.find(dataset, period, v_to)
    va, vb = store.values(a.id), store.values(b.id)
    ma, mb = set(store.missing(a.id)), set(store.missing(b.id))
    changes = []
    for region in sorted(set(va) | set(vb) | ma | mb):
        old, new = va.get(region), vb.get(region)
        row: dict[str, Any] = {
            "region": region,
            "old": None if old is None else str(old),
            "new": None if new is None else str(new),
        }
        if old is not None and new is not None:
            if old == new:
                continue
            row["kind"] = "changed"
            row["delta"] = str(new - old)
            if old == 0:
                row["pct"], row["warn"] = None, True
            else:
                pct = (new - old) / old * 100
                row["pct"], row["warn"] = round(float(pct), 2), abs(pct) > Decimal(str(warn_pct))
        elif old is not None:
            row["kind"] = "became_missing"  # ingest keeps every known region in coverage
            row["warn"] = True
        elif new is not None:
            row["kind"] = "became_present" if region in ma else "added"
            row["warn"] = False
        else:
            continue
        changes.append(row)
    total_a, total_b = sum(va.values(), Decimal(0)), sum(vb.values(), Decimal(0))
    return {
        "dataset": dataset,
        "period": period,
        "from": v_from,
        "to": v_to,
        "warn_pct": warn_pct,
        "total_from": str(total_a),
        "total_to": str(total_b),
        "changes": changes,
        "warnings": sum(1 for c in changes if c["warn"]),
    }
