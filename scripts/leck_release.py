"""Fetch only a SHA-pinned Linux release. This module never executes downloaded code."""
import hashlib
import json
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

REPO = "Goldbach-Proofs/leck"
API = "https://api.github.com/repos/"
VERSION = r"v(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})"
DIGEST = r"[a-f0-9]{64}"
PLATFORM = "x86_64-unknown-linux-gnu"
TOOLCHAIN = b"leanprover/lean4:v4.36.0"
BINS = ("leck", "leck-worker", "leck-kernel")


def version(tag):
    match = re.fullmatch(VERSION, tag)
    if not match:
        raise ValueError("invalid version")
    return tuple(map(int, match.groups()))


def read_url(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": "goldbach-release-control"})
    with urllib.request.urlopen(req, timeout=90) as response:
        if not response.url.startswith("https://"):
            raise ValueError("untrusted redirect")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized response")
    return data


def api(path):
    return json.loads(read_url(API + path, 4 << 20))


def unpack(archive, stem, dest):
    wanted = {"bin/" + name for name in BINS} | {"lean-toolchain"}
    (dest / "bin").mkdir(parents=True)
    with tarfile.open(archive, "r|gz") as tar:
        seen = set()
        size = 0
        for member in tar:
            size += member.size
            if len(tar.members) > 20000 or size > 1 << 30:
                raise ValueError("oversized archive")
            if member.isdir() and member.name == stem:
                continue
            if not member.name.startswith(stem + "/"):
                raise ValueError("unexpected archive root")
            name = member.name[len(stem) + 1:]
            if name not in wanted:
                continue
            if name in seen or not member.isfile() or not 0 < member.size <= 512 << 20:
                raise ValueError("invalid member")
            seen.add(name)
            with tar.extractfile(member) as src, (dest / name).open("xb") as out:
                shutil.copyfileobj(src, out)
            (dest / name).chmod(0o755 if name.startswith("bin/") else 0o644)
    if seen != wanted or (dest / "lean-toolchain").read_bytes().strip() != TOOLCHAIN:
        raise ValueError("missing executable or wrong Lean version")
    (dest / "bin").chmod(0o755)
    dest.chmod(0o755)


def fetch(tag, digest, dest, *, cache=None):
    version(tag)
    if not re.fullmatch(DIGEST, digest):
        raise ValueError("invalid SHA-256")
    release = api(f"{REPO}/releases/tags/{tag}")
    if release["draft"] or release["prerelease"] or release["tag_name"] != tag:
        raise ValueError("expected stable release")
    stem = f"leck-{tag}-{PLATFORM}"
    name = stem + ".tar.gz"
    url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
    [asset] = [item for item in release["assets"] if item["name"] == name]
    if asset["digest"] != "sha256:" + digest or asset["browser_download_url"] != url:
        raise ValueError("unexpected release asset or digest")
    cached = cache / name if cache is not None else None
    if cached is not None and (cached.exists() or cached.is_symlink()):
        if cached.is_symlink() or not cached.is_file() or cached.stat().st_size > 256 << 20:
            raise ValueError("invalid cached asset")
        data = cached.read_bytes()
    else:
        data = read_url(url, 256 << 20)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("corrupt release")
    with tempfile.NamedTemporaryFile() as archive:
        archive.write(data)
        archive.flush()
        unpack(archive.name, stem, dest)


if __name__ == "__main__":
    if len(sys.argv) != 5 or sys.argv[1] != "verify":
        raise SystemExit("usage: verify VERSION SHA256 DEST")
    fetch(sys.argv[2], sys.argv[3], Path(sys.argv[4]))
