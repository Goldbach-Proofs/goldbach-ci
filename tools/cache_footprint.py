#!/usr/bin/env python3
"""Summarize sanitized cache snapshots offline. See docs/cache-footprint.md."""

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path

# See master/scheduler.py. CI lookup counters have a kind, not a codec.
FORMATS = {
    "olean": (".olean.zst", ".oleanz", ".olean"),
    "leck_record": (".leck.tar.zst", ".leck.tar.gz"),
}
SUFFIXES = tuple(suffix for formats in FORMATS.values() for suffix in formats)
COMPRESSED = (".olean.zst", ".oleanz")


class InputError(Exception):
    """Only fixed, non-sensitive diagnostics should reach the CLI."""


def rows(path: Path, *fields: str) -> Iterator[dict[str, str]]:
    required = {"module", "cache_key", *fields}
    allowed = required | ({"raw_bytes"} if "size_bytes" in fields else set())
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        names = reader.fieldnames or []
        if len(names) != len(set(names)) or not required <= set(names) <= allowed:
            raise InputError("unexpected CSV header")
        for row in reader:
            if None in row or None in row.values() or not row["module"].strip():
                raise InputError(f"invalid CSV row at line {reader.line_num}")
            yield row


def candidates(path: Path) -> tuple[int, dict[str, str]]:
    versions = defaultdict(set)
    for row in rows(path):
        versions[row["module"]].add(row["cache_key"])
    # A key includes the module name. A reused alias is ambiguous too.
    owners = Counter(key for keys in versions.values() for key in keys)
    selected = {}
    for module, keys in versions.items():
        if len(keys) == 1:
            key = next(iter(keys))
            if re.fullmatch("[0-9a-f]{64}", key) and owners[key] == 1:
                selected[module] = key
    return len(versions), selected


def number(value: str) -> int | None:
    if not value:
        return None
    if not re.fullmatch("[0-9]{1,20}", value):
        raise InputError("expected a non-negative decimal integer or an empty cell")
    return int(value)


def summarize(
    path: Path, total: int, selected: dict[str, str], metric: str
) -> dict[str, dict[str, int | float | None]]:
    field = "kind" if metric == "hit_count" else "suffix"
    groups = tuple(FORMATS) if field == "kind" else SUFFIXES
    # None marks a duplicate. Neither row order nor identical values can resolve
    # whether repeated records are independent observations or duplicate exports.
    samples: dict[str, dict[str, tuple[int | None, int | None] | None]] = {group: {} for group in groups}
    for row in rows(path, field, metric):
        group = row[field]
        if group not in samples:
            raise InputError("unsupported kind or suffix")
        module = row["module"]
        if selected.get(module) != row["cache_key"]:
            continue
        bucket = samples[group]
        value = number(row[metric])
        raw = number(row.get("raw_bytes", ""))
        if metric == "size_bytes" and (value == 0 or raw == 0):
            raise InputError("byte sizes must be positive or empty")
        bucket[module] = None if module in bucket else (value, raw)

    result = {}
    for group, bucket in samples.items():
        known = [item for item in bucket.values() if item is not None and item[0] is not None]
        stats = {
            "known_modules": len(known),
            "unknown_modules": total - len(known),
            "duplicate_modules": sum(item is None for item in bucket.values()),
            metric: sum(value for value, _ in known) if known else None,
        }
        if metric == "size_bytes" and group in COMPRESSED:
            # Same paired population in the numerator and denominator.
            paired = [(size, raw) for size, raw in known if raw is not None]
            stored_bytes = sum(size for size, _ in paired)
            raw_bytes = sum(raw for _, raw in paired)
            stats.update(
                paired_modules=len(paired),
                paired_size_bytes=stored_bytes or None,
                paired_raw_bytes=raw_bytes or None,
                raw_per_stored=round(raw_bytes / stored_bytes, 6) if paired else None,
            )
        result[group] = stats
    return result


def report(
    candidate_path: Path, inventory: Path, ci_hits: Path | None = None, oss_pv: Path | None = None
) -> dict:
    total, selected = candidates(candidate_path)
    return {
        "candidate_modules": total,
        "unresolved_modules": total - len(selected),
        "inventory": summarize(inventory, total, selected, "size_bytes"),
        "ci_hits": summarize(ci_hits, total, selected, "hit_count") if ci_hits else None,
        "oss_pv": summarize(oss_pv, total, selected, "pv") if oss_pv else None,
    }


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's default message can include paths or arbitrary argument text.
        self.exit(2, "Invalid arguments. See cache_footprint.py --help.\n")


def main() -> None:
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--candidates", required=True, type=Path, help="CSV: module,cache_key")
    parser.add_argument("--inventory", required=True, type=Path, help="CSV: module,cache_key,suffix,size_bytes[,raw_bytes]")
    parser.add_argument("--ci-hits", type=Path, help="CSV: module,cache_key,kind,hit_count")
    parser.add_argument("--oss-pv", type=Path, help="CSV: module,cache_key,suffix,pv")
    args = parser.parse_args()
    try:
        data = report(args.candidates, args.inventory, args.ci_hits, args.oss_pv)
    except InputError as exc:
        parser.exit(2, f"Invalid cache snapshot: {exc}.\n")
    except (OSError, UnicodeError, csv.Error, ValueError):
        parser.exit(2, "Cannot read cache snapshot as UTF-8 CSV.\n")
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
