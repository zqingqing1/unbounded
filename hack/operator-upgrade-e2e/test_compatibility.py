# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: Apache-2.0

import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import compatibility as c


def finals(*tags):
    return [dict(tag_name=t, draft=False, prerelease=False) for t in tags]


class CompatibilityTest(unittest.TestCase):
    def test_numeric_final_versions_only(self):
        releases = finals("v0.9.0", "v0.10.0", "v0.11.0-rc.1")
        self.assertEqual(c.sources("v0.11.0", releases), ["v0.10.0", "v0.9.0"])
        releases += finals("v0.10.03", "v0.10.2+build", "v0.12.0", "v0.11.0")
        releases += [dict(finals("v0.10.1")[0], draft=True),
                     dict(finals("v0.10.2")[0], prerelease=True)]
        self.assertEqual(c.sources("v0.11.0", releases), ["v0.10.0", "v0.9.0"])

    def test_patch_and_platform_matrix(self):
        releases = finals("v0.10.0", "v0.11.0")
        platforms = json.loads(Path(__file__).with_name("platforms.json").read_text())
        self.assertEqual(c.sources("v0.11.1", releases), ["v0.11.0"])
        result = c.plan("v0.11.1", releases, platforms)
        self.assertTrue(result["missing_second_baseline"])
        self.assertEqual(result["include"], [
            dict(source="v0.11.0", target="v0.11.1", **platforms[0])])
        for invalid in ([], platforms * 2, [dict(platforms[0], node_image="kindest/node:latest")]):
            with self.assertRaises(ValueError):
                c.plan("v0.11.1", releases, invalid)

    def test_all_pins_cross_two_distinct_same_line_baselines(self):
        releases = finals("v0.10.8", "v0.11.0", "v0.11.1", "v0.11.2", "v0.11.2")
        platforms = [dict(platform="linux-amd64", kubernetes=k,
                          node_image=f"kindest/node:{k}@sha256:" + "a" * 64)
                     for k in ("v1.35.0", "v1.36.0")]
        result = c.plan("v0.11.3", releases, platforms)
        self.assertFalse(result["missing_second_baseline"])
        self.assertEqual([(r["source"], r["kubernetes"]) for r in result["include"]], [
            ("v0.11.2", "v1.35.0"), ("v0.11.2", "v1.36.0"),
            ("v0.11.1", "v1.35.0"), ("v0.11.1", "v1.36.0")])

    def test_insufficient_or_invalid(self):
        for target in ("v0.11.1", "v0.11.0", "v0.11.0-rc.1", "v0.011.0"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                c.sources(target, finals("v0.10.0"))

    def test_draft_requires_explicit_matching_commit(self):
        releases = finals("v0.11.0")
        releases[0]["draft"] = True
        sha = "a" * 40
        with self.assertRaises(ValueError):
            c.select_release(releases, "v0.11.0", sha)
        with self.assertRaises(ValueError):
            c.select_release(releases, "v0.11.0", sha, "b" * 40)
        self.assertEqual(c.select_release(releases, "v0.11.0", sha, sha), releases[0])

    def test_check_all_digests_before_extracting(self):
        with tempfile.TemporaryDirectory(dir=".") as tmp:
            root = Path(tmp)
            source, target = "v0.10.0", "v0.11.0"
            result = {"include": [dict(source=source, target=target)], "releases": {}}
            for tag in (source, target):
                folder = root / tag
                folder.mkdir()
                with tarfile.open(folder / c.CLI, "w:gz") as archive:
                    member = tarfile.TarInfo("kubectl-unbounded")
                    member.size = 3
                    archive.addfile(member, io.BytesIO(b"cli"))
                (folder / c.AGENT).write_bytes(b"agent")
                result["releases"][tag] = {"assets": {
                    p.name: "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in folder.iterdir()}}
            data = json.dumps(result).encode()
            (root / "plan.json").write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            (root / target / c.AGENT).write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "digest"):
                c.unpack(root, digest, source, target)
            self.assertFalse((root / source / "kubectl-unbounded").exists())
            (root / target / c.AGENT).write_bytes(b"agent")
            with self.assertRaisesRegex(ValueError, "digest"):
                c.unpack(root, "0" * 64, source, target)
            c.unpack(root, digest, source, target)
            self.assertEqual((root / target / "kubectl-unbounded").read_bytes(), b"cli")

    def test_stage_freezes_verified_release_identities(self):
        releases = finals("v0.11.0", "v0.11.1")
        releases[1]["draft"] = True
        sha = "b" * 40
        image = {"reference": "example/operator:v0.11.1", "digest": "sha256:" + "1" * 64}
        payload = {c.AGENT: b"agent", c.CLI: b"cli"}
        for i, release in enumerate(releases):
            tag = release["tag_name"]
            release["id"] = i + 10
            blobs = [f"unbounded-release-bom-{tag}.json", f"unbounded-manifests-{tag}.tar.gz",
                     f"unbounded-operator-{tag}.yaml", f"gantry-{tag[1:]}.tgz", "checksums.txt"]
            for name in blobs:
                payload[name] = b"blob"
                payload[name + ".bundle.json"] = b"signature"
            payload[blobs[0]] = json.dumps({"images": [image]}).encode()
        payload["checksums.txt"] = "".join(
            f"{hashlib.sha256(payload[name]).hexdigest()}  {name}\n"
            for name in (c.CLI, c.AGENT)).encode()
        assets = [dict(name=name, id=i, digest="sha256:" + hashlib.sha256(data).hexdigest())
                  for i, (name, data) in enumerate(payload.items())]

        def download(asset_id, path):
            path.write_bytes(payload[assets[asset_id]["name"]])

        with tempfile.TemporaryDirectory(dir=".") as tmp, \
                patch.object(c, "release_list", return_value=releases), \
                patch.object(c, "tag_sha", return_value=sha), \
                patch.object(c, "asset_list", return_value=assets), \
                patch.object(c, "download", side_effect=download), \
                patch.object(c, "verify") as verifier:
            root = Path(tmp) / "staged"
            verifier.side_effect = ValueError("signature rejected")
            with self.assertRaisesRegex(ValueError, "signature rejected"):
                c.stage(root, "v0.11.1", sha)
            self.assertFalse((root / "plan.json").exists())
            verifier.side_effect = None
            root = Path(tmp) / "verified"
            c.stage(root, "v0.11.1", sha)
            result = json.loads((root / "plan.json").read_text())
            candidate = result["releases"]["v0.11.1"]
            self.assertEqual(candidate["sha"], sha)
            self.assertEqual(candidate["images"], [image])
            self.assertEqual(candidate["assets"][c.AGENT], "sha256:" + hashlib.sha256(b"agent").hexdigest())
            self.assertIn("gantry-0.11.1.tgz", candidate["assets"])
            self.assertIn("v0.11.0", result["releases"])

            payload[c.AGENT] = b"changed"
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                c.stage(Path(tmp) / "changed", "v0.11.1", sha)
            assets[0]["digest"] = "sha256:" + hashlib.sha256(payload[c.AGENT]).hexdigest()
            with self.assertRaisesRegex(ValueError, "signed checksum"):
                c.stage(Path(tmp) / "unsigned", "v0.11.1", sha)
