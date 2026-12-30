# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: Apache-2.0

"""Preview verified upgrade records or propose the published tag's record for review."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

import compatibility as c
from release_pair import STANDARD


PAGE = Path("docs/content/reference/compatibility.md")
HEADER = """---
title: "Upgrade compatibility"
description: "Direct upgrades tested on the standard Unbounded deployment."
---

Each row records a healthy checkpoint on Linux amd64, not uninterrupted
availability or support for other versions, profiles, or rollback. The operator
reconciles managed workloads before the worker and then the gateway agent upgrade.
"""


def images(components, operator):
    items = []
    for name, containers in sorted(components.items()):
        if (name == "unbounded-operator") != operator:
            continue
        if not containers:
            raise ValueError("missing container versions")
        for container, image in sorted(containers.items()):
            ref = image["reference"]
            if not re.fullmatch(r"[\w.-]+", container) or not re.fullmatch(r"[\w./:@-]+", ref):
                raise ValueError("invalid container or image")
            items.append(f"`{name}/{container}: {ref}`")
    return "<br>".join(items)


def render(existing: str, evidence: dict, forced: bool, *, maintenance=False) -> str:
    try:
        plan = evidence["plan"]
        tag = plan["target"]
        expected = c.resolve(tag, [dict(tag_name=s, draft=False, prerelease=False) for s in plan["sources"]])
        if (any(plan[k] != v for k, v in expected.items())
                or evidence != c.aggregate(plan, evidence["results"])
                or any(r["components"].keys() != STANDARD for r in plan["releases"].values())):
            raise ValueError("invalid compatibility evidence")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("malformed compatibility evidence") from exc

    start = f"<!-- compatibility {tag} -->"
    end = f"<!-- /compatibility {tag} -->"
    lines = [start, f"## [{tag}](https://github.com/{c.REPO}/releases/tag/{tag})", ""]
    if forced:
        lines.extend(["**Forced publication:** a green soak and smoke suite were not required.", ""])
    if maintenance:
        lines.extend(["Release branch: soak and smoke tests were skipped.", ""])
    if plan["missing_second_baseline"]:
        lines.extend(["No second baseline was available on this patch line.", ""])
    lines.extend(["| Kubernetes | Direct upgrade | Checkpoint | Operator | Managed components | Worker / gateway agent | Evidence |",
                  "|---|---|---|---|---|---|---|"])
    for row in sorted(evidence["results"], key=lambda r: c.version(r["kubernetes"])):
        for check in row["checkpoints"]:
            agents, components = check["agents"], check["components"]
            lines.append(f"| {row['kubernetes']} | {row['source']} → {tag} | {check['phase']} | "
                         f"{images(components, True)} | {images(components, False)} | "
                         f"{agents['worker']['version']} / {agents['gateway']['version']} | [job]({row['job_url']}) |")
    section = "\n".join([*lines, "", end])
    if start not in existing and end not in existing:
        return (existing or HEADER).rstrip() + "\n\n" + section + "\n"
    before, _, rest = existing.partition(start)
    body, found, after = rest.partition(end)
    if not found or existing.count(start) != 1 or existing.count(end) != 1 or "<!-- compatibility " in body:
        raise ValueError("ambiguous compatibility section")
    return before + section + after


def run(*args):
    return subprocess.check_output(args, text=True, timeout=120).strip()


def ensure_pr(tag, branch):
    url = run("gh", "api", f"{c.API}/pulls?state=open&base=main&head=Azure:{branch}", "--jq", ".[].html_url")
    if not url:
        url = run("gh", "pr", "create", "--repo", c.REPO, "--base", "main", "--head", branch,
                  "--title", f"docs: record verified upgrades to {tag}",
                  "--body", "Review the checkpoint versions and linked jobs before merging.")
    print(url)


def propose(evidence):
    env = os.environ
    tag = env["TAG"]
    prefix = f"https://github.com/{c.REPO}/actions/runs/{env['GITHUB_RUN_ID']}/job/"
    if (env["GITHUB_REPOSITORY"] != c.REPO or env["GITHUB_REF"] != "refs/heads/main"
            or tag != evidence["plan"]["target"] or env["FORCED"] not in ("true", "false")
            or env["FROM_MAIN"] not in ("true", "false")
            or any(r["sha"] != env["SHA"] or not r["job_url"].startswith(prefix) for r in evidence["results"])):
        raise ValueError("untrusted context or wrong release evidence")
    existing = PAGE.read_text() if PAGE.exists() else ""
    page = render(existing, evidence, env["FORCED"] == "true", maintenance=env["FROM_MAIN"] == "false")
    if page == existing:
        print(f"{tag} already recorded on main")
        return

    branch = f"docs/compatibility-{tag}"
    ref = f"refs/heads/{branch}"
    git = ("git", "-c", "credential.helper=!gh auth git-credential")
    previous = run(*git, "ls-remote", "origin", ref).partition("\t")[0]
    PAGE.write_text(page)
    run("git", "add", "--", str(PAGE))
    if previous:
        run(*git, "fetch", "--depth=1", "origin", ref)
        if run("git", "rev-parse", "FETCH_HEAD^{tree}") == run("git", "write-tree"):
            ensure_pr(tag, branch)
            return
    run("git", "-c", "user.name=github-actions[bot]",
        "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-m", f"docs: record verified upgrades to {tag}", "--", str(PAGE))
    run(*git, "push", f"--force-with-lease={ref}:{previous}", "origin", f"HEAD:{ref}")
    ensure_pr(tag, branch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--propose", action="store_true")
    args = parser.parse_args()
    if args.propose:
        c.check_digest(args.file, "sha256:" + os.environ["DIGEST"])
        propose(json.loads(args.file.read_text()))
    else:
        print(render("", json.loads(args.file.read_text()), False))
