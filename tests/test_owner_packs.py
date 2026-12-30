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
