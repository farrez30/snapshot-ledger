from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import analysis
from .store import LedgerError, Store


def _table(rows: list[list[str]], head: list[str]) -> str:
    cells = [head] + rows
    widths = [max(len(str(r[i])) for r in cells) for i in range(len(head))]
    return "\n".join(
        "  ".join(str(c).ljust(w) for c, w in zip(r, widths, strict=True)).rstrip() for r in cells
    )


def _print_totals(result: dict[str, Any]) -> None:
    rows = [[g, v["total"], str(v["months_present"])] for g, v in result["regions"].items()]
    print(f"{result['quarter']}\n" + _table(rows, ["region", "total", "months"]))
    for m in result["missing"]:
        print(f"missing: {m['region']} in {m['period']}")
    for p in result["missing_periods"]:
        print(f"missing period: {p} (no release)")
    print(f"result sha256: {result['result_sha256']}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="snapshot-ledger", description=__doc__)
    p.add_argument("--store", default="ledger", help="store folder (default: ./ledger)")
    sub = p.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("ingest", help="record a file as immutable releases")
    i.add_argument("file")
    i.add_argument("--dataset", required=True)
    i.add_argument("--covers", required=True, help="YYYY-MM or YYYY-MM..YYYY-MM")
    i.add_argument("--expect", default="", help="comma-separated regions that must be present")
    i.add_argument("--at", help="publication time, ISO 8601 (default: now)")

    ls = sub.add_parser("list", help="list releases")
    ls.add_argument("--dataset")
    ls.add_argument("--current", action="store_true", help="only the latest version per period")

    d = sub.add_parser("diff", help="compare two versions of one period")
    d.add_argument("--dataset", required=True)
    d.add_argument("--period", required=True)
    d.add_argument("--from", dest="v_from", type=int, required=True)
    d.add_argument("--to", dest="v_to", type=int, required=True)
    d.add_argument("--warn-pct", type=float, default=10.0)
    d.add_argument("--fail-on-warn", action="store_true")

    t = sub.add_parser("totals", help="quarterly totals per region")
    t.add_argument("--dataset")
    t.add_argument("--quarter")
    t.add_argument("--as-of", help="use the releases that were current at this time")
    t.add_argument("--manifest-out", help="write the run manifest here")
    t.add_argument("--manifest", help="re-run from a manifest instead of the current view")
    t.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except (LedgerError, OSError, sqlite3.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    store = Store(args.store)
    try:
        if args.cmd == "ingest":
            expect = tuple(x.strip() for x in args.expect.split(",") if x.strip())
            made = store.ingest(args.file, args.dataset, args.covers, expect, args.at)
            if not made:
                print("already ingested, nothing to do")
            for r in made:
                miss = store.missing(r.id)
                print(
                    f"{r.dataset} {r.period} v{r.version} sha256:{r.sha256[:12]}"
                    + (f"  missing: {', '.join(miss)}" if miss else "")
                )
        elif args.cmd == "list":
            rows = [
                [str(r.id), r.dataset, r.period, f"v{r.version}", r.sha256[:12], r.published_at]
                for r in store.releases(args.dataset, args.current)
            ]
            print(_table(rows, ["id", "dataset", "period", "ver", "sha256", "published"]))
        elif args.cmd == "diff":
            res = analysis.diff_versions(
                store, args.dataset, args.period, args.v_from, args.v_to, args.warn_pct
            )
            print(
                f"{res['dataset']} {res['period']}  v{res['from']} -> v{res['to']}  "
                f"total {res['total_from']} -> {res['total_to']}"
            )
            rows = [
                [
                    c["region"],
                    c["kind"],
                    c["old"] or "-",
                    c["new"] or "-",
                    "-" if c.get("pct") is None else f"{c['pct']:+.2f}%",
                    "WARN" if c["warn"] else "",
                ]
                for c in res["changes"]
            ]
            print(_table(rows, ["region", "change", "old", "new", "pct", ""]) if rows else "no changes")
            print(f"{res['warnings']} warning(s) at threshold {res['warn_pct']}%")
            return 1 if args.fail_on_warn and res["warnings"] else 0
        elif args.cmd == "totals":
            if args.manifest:
                result = analysis.rerun(store, args.manifest)
            else:
                if not (args.dataset and args.quarter):
                    raise LedgerError("totals needs --dataset and --quarter, or --manifest")
                rels = analysis.select_releases(store, args.dataset, args.quarter, args.as_of)
                result = analysis.quarterly_totals(store, rels, args.quarter)
                if args.manifest_out:
                    manifest = analysis.run_manifest(args.dataset, args.quarter, rels, args.as_of)
                    Path(args.manifest_out).write_text(
                        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
                    )
            print(json.dumps(result, indent=2)) if args.json else _print_totals(result)
    finally:
        store.close()
    return 0
