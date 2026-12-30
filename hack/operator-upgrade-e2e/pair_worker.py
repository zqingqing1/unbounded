# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: Apache-2.0

"""Join the existing Ubuntu VM without running the development controller suite."""

from ipaddress import ip_network
import json
import os
from pathlib import Path
import sys
import tempfile

from release_pair import (CONTROL, CONTROL_POOL, GATEWAY, GW_IP, GW_NODE, KIND_POOL,
                          VM_IP, INITIAL_GATEWAY_POOL, kubectl, require, run)


def guest_pool(cidr, worker_pool=None):
    try:
        pool = ip_network(cidr)
    except ValueError:
        raise RuntimeError("invalid guest Pod CIDR") from None
    require(pool.version == 4 and pool.prefixlen == 24 and pool.subnet_of(ip_network("10.244.0.0/16"))
            and str(pool) not in (CONTROL_POOL, KIND_POOL, worker_pool), "unexpected guest Pod CIDR")
    return str(pool)


def set_site_pool(site, pool):
    kubectl("patch", "sites.unbounded-cloud.io/" + site, "--type=json", "-p", json.dumps([
        {"op": "test", "path": "/spec/podCidrAssignments/0/assignmentEnabled", "value": False},
        {"op": "replace", "path": "/spec/podCidrAssignments/0/cidrBlocks", "value": [pool]},
    ]))


def bootstrap(cli, config, endpoint, ssh, *, gateway=False):
    # The Docker IP is reachable from the VM and in the API certificate SANs.
    # Render directly against it so the CLI verifies TLS before emitting a script.
    with tempfile.TemporaryDirectory(dir=Path(config).parent) as folder:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as copy:
            copy.write(Path(config).read_bytes())
        run("kubectl", "--kubeconfig", copy.name, "config", "set-cluster", "kind-operator-pair",
            "--server", endpoint)
        script = run(cli, "machine", "manual-bootstrap", GW_NODE if gateway else "operator-pair-vm",
                     "--kubeconfig", copy.name, "--site", "gateway" if gateway else "default",
                     "--agent-version", os.environ["PAIR_SOURCE"], "--node-ip", GW_IP if gateway else VM_IP, timeout=120)
    require(script.startswith("#!/bin/bash\n") and f'"ApiServer": "{endpoint}"' in script,
            "unexpected bootstrap script or API endpoint")
    run(*ssh, "sudo -n bash -s", stdin=script + "\n", timeout=1200)


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent" / "e2e-kind"))
    import e2e as harness

    gateway = harness.VM_NAME == GW_NODE
    require(harness.KIND_CONTAINER == CONTROL and (harness.VM_NAME, harness.VM_IP) in
            {(GW_NODE, GW_IP), ("operator-pair-vm", VM_IP)}, "unexpected cluster or VM")
    harness.pin_kubeconfig("configure-kind-kube-proxy")
    if not gateway:
        harness.configure_kind_kube_proxy()
    harness.wait_for_cloud_init()
    ssh = ["ssh", *harness.SSH_OPTS, "-o", "ServerAliveInterval=30", harness.SSH_TARGET]
    if gateway:
        run(*ssh, "sysctl", "-n", *[f"net.ipv4.neigh.default.gc_thresh{i}" for i in range(1, 4)])
        route = run(*ssh, "ip", "-4", "route", "get", VM_IP).split()
        require("via" not in route and GW_IP in route, "gateway must reach worker directly on bridge")
    bootstrap(Path(os.environ["RUNNER_TEMP"]) / "verified" / os.environ["PAIR_SOURCE"] / "kubectl-unbounded",
              os.environ["KUBECONFIG"], harness.kind_api_server_url(),
              ssh, gateway=gateway)
    kubectl("wait", "--for=create", "node/" + harness.VM_NAME, "--timeout=300s", timeout=310)
    node = "node/" + harness.VM_NAME
    print(f"Waiting for Kubernetes to allocate a Pod CIDR to {node}", flush=True)
    kubectl("wait", "--for=jsonpath={.spec.podCIDR}", node, "--timeout=180s", timeout=190)
    pool = guest_pool(kubectl("get", node, "-o", "jsonpath={.spec.podCIDR}"),
                      os.environ["PAIR_WORKER_CIDR"] if gateway else None)
    print(f"{node} allocated {pool}", flush=True)
    # Both Sites require an initial range, but Kubernetes can skip or reuse a block.
    if not gateway and pool == INITIAL_GATEWAY_POOL:
        set_site_pool("gateway", "10.244.4.0/24")
    set_site_pool("gateway" if gateway else "default", pool)
    with open(os.environ["GITHUB_ENV"], "a") as env:
        print(("PAIR_GATEWAY_CIDR=" if gateway else "PAIR_WORKER_CIDR=") + pool, file=env)
    if gateway:
        kubectl("label", "node", GW_NODE, GATEWAY + "=true", "--overwrite")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
