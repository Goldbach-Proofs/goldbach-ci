#!/usr/bin/env python3
"""Slim bootstrap packer & elastic golden-image cache slimmer powered by `oleanz v0.4.0+`.

Why this exists:
- A standard `tar | zstd` bootstrap of `base/lean` + `lean-4.36.0` is ~3.5 GiB because
  general-purpose compressors only achieve ~3x on Lean 4 `.olean`/`.olean.private` files.
- `oleanz pack` (`OLZP\\x01`, `s13`) compresses multi-module `.olean` trees at **17x-22x**
  with 100% SHA-256 bit-exact reconstruction, cutting bootstrap size by ~70%-85% and
  accelerating cross-region / elastic node cold-start.
- `slim-cache` audits (and optionally prunes with `--apply`) never-hit / evicted local
  `.olean` files so elastic golden images fit comfortably on `512 GiB` (or `256 GiB`)
  ESSD disks instead of `1024 GiB` (~19%-29% lower Spot node hourly cost).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from compression import zstd
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

MANIFEST_FORMAT = "goldbach-olnz-bootstrap-v1"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _collect_olean_covered(src: Path) -> tuple[set[str], int, int]:
    """Return relative POSIX paths covered by `oleanz pack <src>`, plus (file_count, raw_bytes)."""
    covered: set[str] = set()
    raw_bytes = 0
    for root, _dirs, files in os.walk(src, followlinks=False):
        root_p = Path(root)
        file_set = set(files)
        for fn in files:
            if not fn.endswith(".olean"):
                continue
            primary = root_p / fn
            if primary.is_symlink() or not primary.is_file():
                continue
            rel_primary = primary.relative_to(src).as_posix()
            covered.add(rel_primary)
            raw_bytes += primary.stat().st_size
            for suf in (".server", ".private"):
                comp_name = fn + suf
                if comp_name in file_set:
                    comp_p = root_p / comp_name
                    if not comp_p.is_symlink() and comp_p.is_file():
                        covered.add(comp_p.relative_to(src).as_posix())
                        raw_bytes += comp_p.stat().st_size
    return covered, len(covered), raw_bytes


def pack_base(
    src: Path,
    out_dir: Path,
    *,
    oleanz_bin: str = "oleanz",
    mode: str = "s13",
    level: int = 9,
    bucket_size: int = 128,
    threads: int = 8,
    zstd_level: int = 6,
) -> dict[str, Any]:
    """Pack a Lean base/toolchain directory into `oleans.olnzpack` + `non_olean.tar.zst`."""
    src = src.resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"source directory not found: {src}")
    out_dir.mkdir(parents=True, exist_ok=True)

    covered, olean_files, olean_raw_bytes = _collect_olean_covered(src)
    olnz_path = out_dir / "oleans.olnzpack"
    non_olean_path = out_dir / "non_olean.tar.zst"

    # 1. Pack all .olean/.server/.private trees via `oleanz pack`
    if olean_files > 0:
        cmd = [
            oleanz_bin,
            "pack",
            str(src),
            "-o",
            str(olnz_path),
            "--mode",
            mode,
            "--level",
            str(level),
            "--bucket-size",
            str(bucket_size),
            "--threads",
            str(max(1, threads)),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"oleanz pack failed (rc={proc.returncode}): {proc.stderr or proc.stdout}")
        olnz_bytes = olnz_path.stat().st_size
        olnz_sha = _sha256_file(olnz_path)
    else:
        olnz_path.unlink(missing_ok=True)
        olnz_bytes = 0
        olnz_sha = ""

    # 2. Pack all non-.olean files, symlinks, and directory metadata into non_olean.tar.zst
    non_olean_files = 0
    non_olean_raw_bytes = 0
    with zstd.open(non_olean_path, "wb", level=zstd_level) as zout:
        with tarfile.open(fileobj=zout, mode="w|") as tf:
            for root, dirs, files in os.walk(src, followlinks=False):
                dirs.sort()
                files.sort()
                root_p = Path(root)
                rel_dir = root_p.relative_to(src).as_posix()
                if rel_dir != ".":
                    tf.add(root_p, arcname=rel_dir, recursive=False)
                for fn in files:
                    fp = root_p / fn
                    rel = fp.relative_to(src).as_posix()
                    if rel in covered:
                        continue
                    tf.add(fp, arcname=rel, recursive=False)
                    non_olean_files += 1
                    if not fp.is_symlink() and fp.is_file():
                        non_olean_raw_bytes += fp.stat().st_size

    non_olean_comp_bytes = non_olean_path.stat().st_size
    non_olean_sha = _sha256_file(non_olean_path)

    ver_proc = subprocess.run([oleanz_bin, "--version"], capture_output=True, text=True, check=False)
    oleanz_ver = (ver_proc.stdout or ver_proc.stderr or "").strip()

    total_raw = olean_raw_bytes + non_olean_raw_bytes
    total_packed = olnz_bytes + non_olean_comp_bytes
    manifest: dict[str, Any] = {
        "format": MANIFEST_FORMAT,
        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "source_name": src.name,
        "oleanz_version": oleanz_ver,
        "oleanz_mode": mode,
        "oleanz_level": level,
        "bucket_size": bucket_size,
        "olean_files": olean_files,
        "olean_raw_bytes": olean_raw_bytes,
        "oleans_olnzpack_bytes": olnz_bytes,
        "oleans_olnzpack_sha256": olnz_sha,
        "non_olean_files": non_olean_files,
        "non_olean_raw_bytes": non_olean_raw_bytes,
        "non_olean_tar_zst_bytes": non_olean_comp_bytes,
        "non_olean_tar_zst_sha256": non_olean_sha,
        "total_raw_bytes": total_raw,
        "total_packed_bytes": total_packed,
        "overall_ratio": round(total_raw / max(1, total_packed), 2),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _safe_extract_tar_zst(tar_zst: Path, dst: Path) -> None:
    dst_res = dst.resolve()
    with zstd.open(tar_zst, "rb") as zin:
        with tarfile.open(fileobj=zin, mode="r|") as tf:
            for member in tf:
                name = member.name.lstrip("./")
                if not name:
                    continue
                target = (dst_res / name).resolve()
                if target != dst_res and dst_res not in target.parents:
                    raise ValueError(f"unsafe tar path: {member.name!r}")
                if member.issym() or member.islnk():
                    link_target = Path(member.linkname)
                    if link_target.is_absolute():
                        raise ValueError(f"absolute symlink disallowed: {member.name!r} -> {member.linkname!r}")
                    resolved_link = (target.parent / link_target).resolve()
                    if resolved_link != dst_res and dst_res not in resolved_link.parents:
                        raise ValueError(f"escaping symlink disallowed: {member.name!r} -> {member.linkname!r}")
                tf.extract(member, path=dst_res, set_attrs=True)


def unpack_base(
    bundle_dir: Path,
    dst: Path,
    *,
    oleanz_bin: str = "oleanz",
    threads: int = 8,
) -> dict[str, Any]:
    """Verify SHA-256 digests and reconstruct a bit-exact Lean base/toolchain directory."""
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ValueError(f"unsupported bootstrap manifest format: {manifest.get('format')!r}")

    non_olean_path = bundle_dir / "non_olean.tar.zst"
    if _sha256_file(non_olean_path) != manifest["non_olean_tar_zst_sha256"]:
        raise ValueError("non_olean.tar.zst sha256 mismatch")

    dst.mkdir(parents=True, exist_ok=True)
    _safe_extract_tar_zst(non_olean_path, dst)

    if manifest["olean_files"] > 0:
        olnz_path = bundle_dir / "oleans.olnzpack"
        if _sha256_file(olnz_path) != manifest["oleans_olnzpack_sha256"]:
            raise ValueError("oleans.olnzpack sha256 mismatch")
        cmd = [
            oleanz_bin,
            "unpack",
            str(olnz_path),
            "-o",
            str(dst),
            "--threads",
            str(max(1, threads)),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"oleanz unpack failed (rc={proc.returncode}): {proc.stderr or proc.stdout}")
    return manifest


def slim_local_olean_cache(
    cache_dir: Path,
    db_path: Path,
    *,
    keep_recent_days: int = 14,
    apply: bool = False,
) -> dict[str, Any]:
    """Audit (and with `apply=True`, prune) evicted and stale zero-hit local `.olean` files.

    Designed for shrinking elastic golden images from 1024 GiB -> 512 GiB by keeping only
    `hit_count > 0` or recently created/hit `.olean` artifacts.
    """
    olean_dir = cache_dir / "olean"
    if not olean_dir.is_dir():
        raise FileNotFoundError(f"olean cache dir not found: {olean_dir}")

    cutoff_iso = (datetime.now(UTC) - timedelta(days=keep_recent_days)).isoformat().replace("+00:00", "Z")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        db_meta: dict[str, tuple[str, int, str, str]] = {}
        for ck, status, hc, lh, cr in con.execute(
            "SELECT cache_key, status, hit_count, last_hit_at, created_at FROM cache_objects WHERE kind = 'olean'"
        ):
            prev = db_meta.get(ck)
            if prev is None or status == "available":
                db_meta[ck] = (status, int(hc or 0), lh or "", cr or "")
    finally:
        con.close()

    total_files = 0
    total_bytes = 0
    keep_files = 0
    keep_bytes = 0
    prune_candidates: list[tuple[Path, int, str]] = []

    for entry in olean_dir.iterdir():
        if not entry.is_file() or entry.is_symlink():
            continue
        sz = entry.stat().st_size
        total_files += 1
        total_bytes += sz
        ck = entry.name.split(".", 1)[0]
        meta = db_meta.get(ck)
        if meta is None:
            # Keep unknown/in-flight files conservatively
            keep_files += 1
            keep_bytes += sz
            continue
        status, hc, lh, cr = meta
        if status == "evicted":
            prune_candidates.append((entry, sz, "evicted"))
        elif hc == 0 and max(lh, cr) < cutoff_iso:
            prune_candidates.append((entry, sz, f"zero_hit_older_than_{keep_recent_days}d"))
        else:
            keep_files += 1
            keep_bytes += sz

    prune_bytes = sum(sz for _, sz, _ in prune_candidates)
    deleted_files = 0
    deleted_bytes = 0
    if apply:
        for path, sz, _reason in prune_candidates:
            try:
                path.unlink(missing_ok=True)
                deleted_files += 1
                deleted_bytes += sz
            except OSError:
                pass

    return {
        "apply": apply,
        "keep_recent_days": keep_recent_days,
        "cutoff_utc": cutoff_iso,
        "total_files": total_files,
        "total_gib": round(total_bytes / 1073741824.0, 2),
        "keep_files": keep_files,
        "keep_gib": round(keep_bytes / 1073741824.0, 2),
        "prune_candidate_files": len(prune_candidates),
        "prune_candidate_gib": round(prune_bytes / 1073741824.0, 2),
        "deleted_files": deleted_files,
        "deleted_gib": round(deleted_bytes / 1073741824.0, 2),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Goldbach CI oleanz v0.4.0 bootstrap packer & cache slimmer")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_pack = sub.add_parser("pack-base", help="Pack Lean base/toolchain into .olnzpack + non_olean.tar.zst")
    p_pack.add_argument("--src", type=Path, required=True)
    p_pack.add_argument("--out", type=Path, required=True)
    p_pack.add_argument("--oleanz-bin", default=shutil.which("oleanz") or "oleanz")
    p_pack.add_argument("--mode", default="s13", choices=("s13", "s12", "s11", "s4"))
    p_pack.add_argument("--level", type=int, default=9)
    p_pack.add_argument("--bucket-size", type=int, default=128)
    p_pack.add_argument("--threads", type=int, default=8)
    p_pack.add_argument("--zstd-level", type=int, default=6)

    p_unpack = sub.add_parser("unpack-base", help="Verify and unpack a slim bootstrap bundle")
    p_unpack.add_argument("--bundle", type=Path, required=True)
    p_unpack.add_argument("--dst", type=Path, required=True)
    p_unpack.add_argument("--oleanz-bin", default=shutil.which("oleanz") or "oleanz")
    p_unpack.add_argument("--threads", type=int, default=8)

    p_slim = sub.add_parser("slim-cache", help="Audit/prune stale zero-hit & evicted local .olean files")
    p_slim.add_argument("--cache-dir", type=Path, required=True)
    p_slim.add_argument("--db", type=Path, required=True)
    p_slim.add_argument("--keep-recent-days", type=int, default=14)
    p_slim.add_argument("--apply", action="store_true", help="Actually delete candidates (default is dry-run)")

    args = ap.parse_args(argv)
    if args.cmd == "pack-base":
        res = pack_base(
            args.src,
            args.out,
            oleanz_bin=args.oleanz_bin,
            mode=args.mode,
            level=args.level,
            bucket_size=args.bucket_size,
            threads=args.threads,
            zstd_level=args.zstd_level,
        )
    elif args.cmd == "unpack-base":
        res = unpack_base(args.bundle, args.dst, oleanz_bin=args.oleanz_bin, threads=args.threads)
    else:
        res = slim_local_olean_cache(
            args.cache_dir, args.db, keep_recent_days=args.keep_recent_days, apply=args.apply
        )

    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
