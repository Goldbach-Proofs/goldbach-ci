import json

import pytest

from goldbach_ci.worker.owner_packs import attach_support


def test_support_is_private_to_exact_entry_and_cannot_shadow(tmp_path):
    pack = tmp_path / "packs" / "approved"
    artifact = pack / "out" / "Support" / "Foo.olean"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"fixture")
    artifact.chmod(0o444)
    entry = "Conjectures.Desk.A"
    index = {"entries": {entry: "a"}, "support": {"Support.Foo": [".olean"]},
             "sources": {"Support.Foo": "b"}}
    (pack / "index.json").write_text(json.dumps(index))
    out = tmp_path / "out"
    assert attach_support({"other": "a"}, out, set(), pack.parent) == []
    with pytest.raises(ValueError):
        attach_support({entry: "stale"}, out, set(), pack.parent)
    with pytest.raises(ValueError):
        attach_support({entry: "a"}, out, {"Support.Foo"}, pack.parent)
    assert not out.exists()
    assert attach_support({entry: "a"}, out, set(), pack.parent) == ["Support.Foo"]
    assert (out / "Support" / "Foo.olean").read_bytes() == b"fixture"


def test_named_packs_same_commit_are_selected_independently(tmp_path, monkeypatch):
    import hashlib

    from goldbach_ci.worker import owner_packs

    rev = "1" * 40
    root = tmp_path / "packs"
    for name in ("fixturea", "fixtureb"):
        mod = name.title()
        pack = root / (name + "-" + rev)
        (pack / "out").mkdir(parents=True)
        artifact = pack / "out" / (mod + ".olean")
        artifact.write_bytes(b"fixture")
        artifact.chmod(0o444)
        raw = json.dumps({"sources": {mod: name}, "support": {mod: [".olean"]}, "entries": {}}).encode()
        (pack / "index.json").write_bytes(raw)
        monkeypatch.setitem(owner_packs.REGISTRY, name, (rev, hashlib.sha256(raw).hexdigest(), 1))
        monkeypatch.setitem(owner_packs.MODULES, mod, name)
    assert attach_support({}, tmp_path / "single", set(), root, imports=["Fixturea"]) == ["Fixturea"]
    assert not (tmp_path / "single/Fixtureb.olean").exists()
    both = ["Fixturea", "Fixtureb"]
    assert attach_support({}, tmp_path / "mixed", set(), root, imports=both) == both


def test_gln_does_not_shadow_base_defs(tmp_path, monkeypatch):
    import hashlib

    from goldbach_ci.shared.base_snapshot import LIB
    from goldbach_ci.worker import owner_packs

    base, out = tmp_path / "base", tmp_path / "out"
    (base / LIB / "ResearchSupport").mkdir(parents=True)
    for name in ("ResearchSupport.olean", "ResearchSupport/Defs.olean", "ResearchSupport/Defs.ir"):
        (base / LIB / name).write_bytes(b"base")
    mod = "ResearchSupport.DeltaGln.Entry"
    pack = tmp_path / "packs" / ("a"*40)
    part = pack / "out/ResearchSupport/DeltaGln/Entry.olean"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"pack")
    raw = json.dumps({"sources": {mod:"h"}, "support": {mod:[".olean"]}, "entries": {}}).encode()
    (pack / "index.json").write_bytes(raw)
    monkeypatch.setitem(owner_packs.REGISTRY, "fixture", (pack.name, hashlib.sha256(raw).hexdigest(), 1))
    monkeypatch.setitem(owner_packs.MODULES, mod, "fixture")
    assert attach_support({}, out, set(), pack.parent, imports=[mod], base_dir=base) == [mod]
    assert (out / "ResearchSupport/Defs.olean").read_bytes() == b"base"
    assert (out / "ResearchSupport/Defs.ir").read_bytes() == b"base"
    assert (out / "ResearchSupport.olean").read_bytes() == b"base"
