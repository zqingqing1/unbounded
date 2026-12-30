# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: Apache-2.0

"""Freeze verified release inputs without executing any release payload."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile


REPO = "Azure/unbounded"
API = f"repos/{REPO}"
CLI = "kubectl-unbounded-linux-amd64.tar.gz"
AGENT = "unbounded-agent-linux-amd64"
FINAL = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def version(tag):
    match = FINAL.fullmatch(tag)
    if not match:
        raise ValueError(f"not a final release: {tag}")
    return tuple(map(int, match.groups()))


def sources(target: str, releases: list[dict]) -> list[str]:
    candidate = version(target)
    tags = {r["tag_name"] for r in releases if r["draft"] is False
            and r["prerelease"] is False and FINAL.fullmatch(r["tag_name"])}
    eligible = [tag for tag in tags if version(tag) < candidate and
                (not candidate[2] or version(tag)[:2] == candidate[:2])]
    if not eligible or (not candidate[2] and len(eligible) < 2):
        raise ValueError(f"insufficient stable baselines for {target}")
    return sorted(eligible, key=version, reverse=True)[:2]


def plan(target: str, releases: list[dict], platforms: list[dict]) -> dict:
    selected = sources(target, releases)
    seen = set()
    for p in platforms:
        k8s = p["kubernetes"]
        prefix = f"kindest/node:{k8s}@"
        if (set(p) != {"platform", "kubernetes", "node_image"} or
                p["platform"] != "linux-amd64" or not FINAL.fullmatch(k8s) or
                k8s in seen or not p["node_image"].startswith(prefix) or
                not DIGEST.fullmatch(p["node_image"][len(prefix):])):
            raise ValueError("invalid or duplicate Kubernetes platform pin")
        seen.add(k8s)
    if not seen:
        raise ValueError("no reviewed platforms")
    return {"schema_version": 1, "sources": selected, "target": target,
            "missing_second_baseline": len(selected) == 1,
            "include": [dict(source=s, target=target, **p) for s in selected for p in platforms]}


def select_release(releases, tag, sha, draft_sha=None):
    matches = [r for r in releases if r["tag_name"] == tag and
               r["draft"] is (draft_sha is not None) and r["prerelease"] is False]
    if (len(matches) != 1 or not re.fullmatch("[a-f0-9]{40}", sha)
            or (draft_sha is not None and sha != draft_sha)):
        raise ValueError(f"missing, ambiguous or mismatched release: {tag}")
    return matches[0]


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_digest(path, expected):
    if "sha256:" + sha256(path) != expected:
        raise ValueError(f"digest mismatch: {path.name}")


def paginated(endpoint, fields):
    lines = subprocess.check_output(
        ["gh", "api", "--paginate", f"{API}/{endpoint}?per_page=100",
         "--jq", f".[] | {{{fields}}} | @json"], text=True, timeout=180)
    return [json.loads(line) for line in lines.splitlines()]


def release_list():
    return paginated("releases", "id,tag_name,draft,prerelease")


def asset_list(release_id):
    return paginated(f"releases/{release_id}/assets", "id,name,digest")


def tag_sha(tag):
    return subprocess.check_output(
        ["gh", "api", f"{API}/commits/refs/tags/{tag}", "--jq", ".sha"],
        text=True, timeout=60).strip()


def download(asset_id, path):
    with path.open("xb") as stream:
        subprocess.run(["gh", "api", "-H", "Accept: application/octet-stream",
                        f"{API}/releases/assets/{asset_id}"], stdout=stream, check=True, timeout=180)


def verify(folder, tag, sha):
    verifier = Path(__file__).resolve().parents[1] / "release" / "verify-release-artifacts.sh"
    env = os.environ.copy()
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    env.update(GITHUB_REPOSITORY=REPO, CHECKSUM_FILES=f"{CLI} {AGENT}",
               RELEASE_ASSETS_FILE=str(folder / "assets.txt"))
    subprocess.run(["bash", verifier, tag, sha, folder], env=env, check=True, timeout=900)


def stage_release(root, releases, tag, draft_sha):
    sha = tag_sha(tag)
    release = select_release(releases, tag, sha, draft_sha)
    assets = asset_list(release["id"])
    by_name = {asset["name"]: asset for asset in assets}
    if len(by_name) != len(assets) or any(len(n.splitlines()) != 1 or "\n" in n or "\r" in n
                                         for n in by_name):
        raise ValueError(f"ambiguous asset list for {tag}")
    folder = root / tag
    folder.mkdir()
    (folder / "assets.txt").write_text("\n".join(sorted(by_name)) + "\n")
    bom = f"unbounded-release-bom-{tag}.json"
    blobs = [bom, f"unbounded-manifests-{tag}.tar.gz", f"unbounded-operator-{tag}.yaml",
             "checksums.txt"]
    chart = f"gantry-{tag[1:]}.tgz"
    if chart in by_name:
        blobs.append(chart)
    digests = {}
    for name in [CLI, AGENT, *blobs, *(n + ".bundle.json" for n in blobs)]:
        asset = by_name.get(name)
        if not asset or not DIGEST.fullmatch(asset["digest"] or ""):
            raise ValueError(f"missing asset or digest for {tag}: {name}")
        download(asset["id"], folder / name)
        check_digest(folder / name, asset["digest"])
        digests[name] = asset["digest"]
    verify(folder, tag, sha)
    # Require exact signed filenames, not a prefix such as an SBOM sibling.
    checksums = (folder / "checksums.txt").read_text().splitlines()
    for name in (CLI, AGENT):
        if f"{digests[name].removeprefix('sha256:')}  {name}" not in checksums:
            raise ValueError(f"missing signed checksum for {tag}: {name}")
    images = json.loads((folder / bom).read_text())["images"]
    if not images or not all(i["reference"] and DIGEST.fullmatch(i["digest"]) for i in images):
        raise ValueError(f"missing image identity for {tag}")
    return {"sha": sha, "id": release["id"], "images": images, "assets": digests}


def resolve(target, releases):
    platforms = json.loads(Path(__file__).with_name("platforms.json").read_text())
    return plan(target, releases, platforms)


def stage(root, target, draft_sha=None):
    releases = release_list()
    result = resolve(target, releases)
    root.mkdir()
    result["releases"] = {
        tag: stage_release(root, releases, tag, draft_sha if tag == target else None)
        for tag in [target, *result["sources"]]
    }
    path = root / "plan.json"
    path.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")
    return sha256(path)


def unpack(root, digest, source, target):
    path = root / "plan.json"
    check_digest(path, "sha256:" + digest)
    result = json.loads(path.read_text())
    if not any(r["source"] == source and r["target"] == target for r in result["include"]):
        raise ValueError("pair not in verified plan")
    for tag in (source, target):
        for name, expected in result["releases"][tag]["assets"].items():
            check_digest(root / tag / name, expected)
    for tag in (source, target):
        folder = root / tag
        binary = folder / "kubectl-unbounded"
        with tarfile.open(folder / CLI, "r:gz") as archive:
            member = archive.getmember(binary.name)
            if not member.isfile():
                raise ValueError("expected a regular CLI binary")
            with archive.extractfile(member) as src, binary.open("xb") as dst:
                shutil.copyfileobj(src, dst)
        binary.chmod(0o755)
        (folder / AGENT).chmod(0o755)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("resolve").add_argument("target")
    prepare = commands.add_parser("stage")
    prepare.add_argument("root", type=Path)
    prepare.add_argument("target")
    prepare.add_argument("--draft-sha", help="Require an upstream draft at this exact commit")
    extract = commands.add_parser("unpack")
    extract.add_argument("root", type=Path)
    extract.add_argument("digest")
    extract.add_argument("source")
    extract.add_argument("target")
    args = parser.parse_args()
    if args.command == "resolve":
        print(json.dumps(resolve(args.target, release_list())))
    elif args.command == "stage":
        print(stage(args.root, args.target, args.draft_sha))
    else:
        unpack(args.root, args.digest, args.source, args.target)


if __name__ == "__main__":
    main()
