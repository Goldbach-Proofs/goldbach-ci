"""Only the master reads Git. No Lake hooks, generated binaries or third-party packs."""
import re
import subprocess

from ..shared.base_snapshot import GRH, LOCKS, MODULE, SEED_GRH


def export_inputs(repo, sha: str) -> dict:
    if not re.fullmatch("[a-f0-9]{40}", sha):
        raise ValueError("expected pinned main commit")
    grh = repo._run_git(["rev-parse", "--verify", f"{sha}:{GRH}"]).decode().strip()
    paths = ["lean/" + f for f in (*LOCKS, "lakefile.toml", "ResearchSupport.lean", "ResearchSupport/Defs.lean")]
    raw = repo._run_git(["ls-tree", "-rlz", sha, "--", *paths, GRH])
    sources, config, modules = {}, {}, []
    blobs = []
    size = 0
    for line in raw.split(b"\0"):
        if not line:
            continue
        head, name = line.split(b"\t", 1)
        path = name.decode()
        mode, kind, oid, length = head.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("non-regular baseline input")
        if path.startswith(GRH + "/") and not path.endswith(".lean"):
            continue
        if path.endswith(".lean"):
            key = path.removeprefix(GRH + "/").removeprefix("lean/").removesuffix(".lean").replace("/", ".")
            if not MODULE.fullmatch(key) or key in modules or key.replace(".", "/") + ".lean" != path.removeprefix(GRH + "/").removeprefix("lean/"):
                raise ValueError("unexpected baseline module")
            if path.startswith(GRH + "/") == key.startswith("ResearchSupport"):
                raise ValueError("baseline root mismatch")
            modules.append(key)
            if grh == SEED_GRH and path.startswith(GRH + "/"):
                continue
        else:
            key = path.removeprefix("lean/")
        size += int(length)
        if size > 128 * 1024**2:
            raise ValueError("baseline sources too large")
        blobs.append((oid, int(length), key, sources if path.endswith(".lean") else config))
    if not {"ResearchSupport", "ResearchSupport.Defs", "Main", "Statements"} <= set(modules):
        raise ValueError("missing baseline entry")
    data = subprocess.run(["git", "--git-dir", str(repo.git_dir), "cat-file", "--batch"],
                          input=b"".join(oid + b"\n" for oid, *_ in blobs), capture_output=True,
                          timeout=90, check=True).stdout
    pos = 0
    for oid, length, name, dst in blobs:
        end = data.index(b"\n", pos)
        if data[pos:end].split() != [oid, b"blob", str(length).encode()]:
            raise ValueError("Git input mismatch")
        pos = end + 1
        dst[name] = data[pos:pos + length].decode()
        pos += length + 1
    return dict(sha=sha, grh=grh, modules=sorted(modules), sources=sources, config=config)
