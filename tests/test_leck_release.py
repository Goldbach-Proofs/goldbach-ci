import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import leck_rollout as ctl  # noqa: E402

OLD = b'leck_bin = "/opt/goldbach-toolchains/leck-v0.5.8/bin/leck"\nleck_worker_bin = "/opt/goldbach-toolchains/leck-v0.5.8/bin/leck-worker"\n'
SHA = "a" * 64


class TestRelease(unittest.TestCase):
    def test_audit_launcher(self):
        exe = "/opt/goldbach-ci-master-faf46a7/.venv/bin/goldbach-ci"
        self.assertTrue(ctl.permitted_launcher(exe))
        self.assertTrue(ctl.permitted_launcher(exe.replace("master", "worker")))
        self.assertFalse(ctl.permitted_launcher(exe.replace("master", "worker").replace("faf46a7", "deadbee")))
        for bad in (exe + " --other", exe.replace("faf46a7", "deadbee"), "/tmp/goldbach-ci"):
            self.assertFalse(ctl.permitted_launcher(bad))

    def test_cached_asset_still_needs_github_and_digest(self):
        r = ctl.release
        tag = "v0.5.8"
        name = f"leck-{tag}-{r.PLATFORM}.tar.gz"
        digest = r.hashlib.sha256(b"archive").hexdigest()
        url = f"https://github.com/{r.REPO}/releases/download/{tag}/{name}"
        asset = dict(name=name, digest="sha256:" + digest, browser_download_url=url)
        meta = dict(draft=False, prerelease=False, tag_name=tag, assets=[asset])
        with tempfile.TemporaryDirectory() as tmp, patch.object(r, "api", return_value=meta), \
                patch.object(r, "read_url") as remote, patch.object(r, "unpack") as unpack:
            cache = Path(tmp)
            path = cache / name
            path.write_bytes(b"archive")
            r.fetch(tag, digest, cache / "out", cache=cache)
            unpack.assert_called_once()
            path.write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "corrupt"):
                r.fetch(tag, digest, cache / "out", cache=cache)
            path.unlink()
            path.symlink_to("missing")
            with self.assertRaisesRegex(ValueError, "invalid cached"):
                r.fetch(tag, digest, cache / "out", cache=cache)
            meta["draft"] = True
            with self.assertRaisesRegex(ValueError, "stable"):
                r.fetch(tag, digest, cache / "out", cache=cache)
            remote.assert_not_called()
            unpack.assert_called_once()

    def test_only_main_dispatch(self):
        job = dict(event="workflow_dispatch", head_branch="main", head_sha=SHA[:40],
                   path=".github/workflows/leck-upgrade.yml", status="completed", conclusion="success",
                   head_repository={"full_name": ctl.REPO}, display_title="Leck v0.5.9 " + SHA)
        self.assertEqual(ctl.approved(job, SHA[:40]), ("v0.5.9", SHA))
        for key, bad in dict(event="push", head_branch="dev", head_sha="old", path="test",
                             conclusion="failure", status="waiting", head_repository=None,
                             display_title="Leck v1.2.3/../ " + SHA).items():
            with self.assertRaises(ValueError):
                ctl.approved(job | {key: bad}, SHA[:40])

    def test_config_minimal_diff(self):
        raw = OLD + b'other = "v0.5.8"\n'
        self.assertEqual(ctl.update(raw, "v0.5.9"), raw.replace(b"0.5.8/bin/", b"0.5.9/bin/"))
        self.assertEqual(ctl.update(raw, "v0.5.8"), raw)
        for tag in ("v0.5.7", "v0.6.1-alpha", "../v0.6.0"):
            with self.assertRaises(ValueError):
                ctl.update(raw, tag)

    def test_binary_link_and_wrong_toolchain(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            for i, bad in enumerate(("ok", "link", "version")):
                archive = base / "file.tar.gz"
                with tarfile.open(archive, "w:gz") as tg:
                    for name in ["bin/" + s for s in ctl.release.BINS] + ["lean-toolchain"]:
                        t = tarfile.TarInfo("rel/" + name)
                        data = b"wrong" if bad == "version" else ctl.release.TOOLCHAIN
                        if bad == "link" and name == "bin/leck":
                            t.type = tarfile.SYMTYPE
                            t.linkname = "/bin/false"
                            data = b""
                        t.size = len(data)
                        tg.addfile(t, io.BytesIO(data))
                if i:
                    with self.assertRaises(ValueError):
                        ctl.release.unpack(archive, "rel", base / str(i))
                else:
                    ctl.release.unpack(archive, "rel", base / str(i))

    def test_switch_and_restore(self):
        for fail in (True, False):
            with tempfile.TemporaryDirectory() as d:
                base = Path(d)
                src = base / "worker.toml"
                src.write_bytes(OLD)
                called = []

                def simulate(unit, exe, candidate, pid, drop):
                    self.assertEqual(src.read_bytes(), OLD)
                    self.assertIn(b"v0.5.9", candidate.read_bytes())
                    drop.parent.mkdir()
                    drop.write_bytes(b"temporary")
                    called.append(unit)
                    if fail and unit == "b":
                        raise RuntimeError("no heartbeat")

                workers = [(u, "cli", src, "1") for u in "ab"]
                with (patch.object(ctl, "nodes", return_value=workers), patch.object(ctl, "SYSTEM", base),
                      patch.object(ctl, "check"), patch.object(ctl, "switch", side_effect=simulate),
                      patch.object(ctl, "show", return_value="2"), patch.object(ctl, "run") as run):
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, "no heartbeat"):
                            ctl.deploy("v0.5.9", 1)
                        self.assertEqual(src.read_bytes(), OLD)
                        self.assertEqual([x.args[2] for x in run.call_args_list if x.args[1] == "restart"], ["b", "a"])
                    else:
                        ctl.deploy("v0.5.9", 1)
                        self.assertEqual(src.read_bytes(), ctl.update(OLD, "v0.5.9"))
                        self.assertEqual((base / "worker.toml.before-1").read_bytes(), OLD)
                        self.assertEqual((base / "worker.toml.next-1").resolve(), src)
                self.assertEqual(called, ["a", "b"])
                self.assertFalse(list(base.rglob("*.conf")))
