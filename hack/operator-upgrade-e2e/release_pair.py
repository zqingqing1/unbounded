# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: Apache-2.0

"""Qualify an operator-only release upgrade on the dedicated kind + VM cluster."""

import argparse
from ipaddress import ip_address, ip_network
import json
import os
from pathlib import Path
import subprocess
import sys
import time


SOURCE, TARGET = "v0.30.0", "v0.32.0"
CONTROL = "operator-pair-control-plane"
KIND_WORKER = "operator-pair-worker"
GATEWAY = "unbounded-cloud.io/unbounded-net-gateway"
GW_NODE, GW_IP = "operator-pair-gateway", "192.168.100.11"
SYSTEM = "unbounded-system"
VM_IP = "192.168.100.10"
CONTROL_IP = "192.168.100.2"
CONTROL_POOL, KIND_POOL = "10.244.0.0/24", "10.244.1.0/24"
INITIAL_WORKER_POOL, INITIAL_GATEWAY_POOL = "10.244.2.0/24", "10.244.3.0/24"
KIND_IP = "192.168.100.3"


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def run(*args, stdin=None, timeout=30):
    # Do not echo CLI output, kubeconfig paths or bootstrap material into CI logs.
    try:
        return subprocess.run(args, input=stdin, text=True, capture_output=True,
                              timeout=timeout, check=True).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"{Path(args[0]).name} {args[1]} failed ({type(exc).__name__})") from None


def kubectl(*args, **kwargs):
    return run("kubectl", *args, **kwargs)


def get(resource, *args):
    return json.loads(kubectl("get", resource, *args, "-o", "json"))


def wait(check, seconds=300):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return check()
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(5)


def ready(obj):
    return (not obj["metadata"].get("deletionTimestamp")
            and any(c["type"] == "Ready" and c["status"] == "True"
                    for c in obj.get("status", {}).get("conditions", [])))


def check_node(node, site, ip, pool):
    status = node["status"]
    require(ready(node) and status["nodeInfo"]["kubeletVersion"].startswith("v1.35."),
            f"{site} node must be Ready with kubelet 1.35")
    addresses = [a["address"] for a in status.get("addresses", []) if a["type"] == "InternalIP"]
    allocated = node["spec"].get("podCIDR")
    name = node["metadata"]["name"]
    require(ip in addresses, f"{name}: expected InternalIP {ip}, got {addresses}")
    require(allocated == pool, f"{name}: expected Pod CIDR {pool}, got {allocated}")


def worker(nodes, containers):
    require(len(nodes) == 4 and containers == {CONTROL, KIND_WORKER}, "expected two kind nodes and two VMs")
    for node in nodes:
        meta = node["metadata"]
        labels = meta["labels"]
        require((labels.get(GATEWAY) == "true") == (meta["name"] == GW_NODE),
                "only the dedicated VM may match gw-main")
        if meta["name"] == CONTROL:
            require("node-role.kubernetes.io/control-plane" in labels
                    and labels.get("unbounded-cloud.io/site") == "cluster", "expected cluster Site control plane")
            check_node(node, "cluster", CONTROL_IP, CONTROL_POOL)
        elif meta["name"] == KIND_WORKER:
            require(labels.get("unbounded-cloud.io/site") == "cluster"
                    and "node-role.kubernetes.io/control-plane" not in labels, "expected non-gateway kind worker")
            check_node(node, "cluster", KIND_IP, KIND_POOL)
        elif meta["name"] == GW_NODE:
            require(labels.get("unbounded-cloud.io/site") == "gateway"
                    and "node-role.kubernetes.io/control-plane" not in labels, "expected gateway Site VM")
            check_node(node, "gateway", GW_IP, os.environ["PAIR_GATEWAY_CIDR"])
        else:
            require("node-role.kubernetes.io/control-plane" not in labels
                    and labels.get("unbounded-cloud.io/site") == "default", "expected default Site worker")
            check_node(node, "default", VM_IP, os.environ["PAIR_WORKER_CIDR"])
    names = {n["metadata"]["name"] for n in nodes}
    fixed = containers | {GW_NODE}
    require(fixed < names and len(names) == 4, "missing kind node or VM")
    return (names - fixed).pop()


def identity(sites, nodes):
    return {"sites": sites, "nodes": {n["metadata"]["name"]: n["metadata"]["uid"] for n in nodes}}


def check_identity(before, current):
    require(before == current, "Site or Node replaced during upgrade")


def rollout(obj, version, vm=None, pods=()):
    meta, spec, status = obj["metadata"], obj["spec"], obj.get("status", {})
    name = meta["name"]
    image = f"ghcr.io/azure/{name}:{version}"

    def correct_image(template):
        return any(c["name"] == ("node" if vm else "controller") and c["image"] == image
                   for c in template["containers"])

    require(not meta.get("deletionTimestamp") and status.get("observedGeneration") == meta["generation"]
            and correct_image(spec["template"]["spec"]), f"{name}: waiting for observed {version} template")
    if not vm:
        desired = spec["replicas"]
        require(desired > 0 and all(status.get(key) == desired for key in
                ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")),
                f"{name}: incomplete rollout")
        return
    require(all(status.get(key) == 4 for key in ("desiredNumberScheduled", "currentNumberScheduled",
                "updatedNumberScheduled", "numberReady", "numberAvailable")), f"{name}: incomplete rollout")
    require(any(p["spec"].get("nodeName") == vm and ready(p) and correct_image(p["spec"])
                and any(ref.get("controller") and ref["uid"] == meta["uid"]
                        for ref in p["metadata"].get("ownerReferences", [])) for p in pods),
            f"{name}: no Ready {version} DaemonSet pod on VM")


def sites():
    result = {}
    for name in ("cluster", "default", "gateway"):
        site = get(f"sites.unbounded-cloud.io/{name}")
        spec = site["spec"]
        require(not site["metadata"].get("deletionTimestamp")
                and spec.get("manageCniPlugin") is (name != "cluster"), f"invalid {name} Site")
        if name != "cluster":
            rules = spec.get("podCidrAssignments") or []
            require(len(rules) == 1 and rules[0].get("assignmentEnabled") is False,
                    "Kubernetes must remain the sole VM Pod CIDR allocator")
        result[name] = site["metadata"]["uid"]
    return result


def snapshot(version):
    nodes = get("nodes")["items"]
    vm = worker(nodes, set(run("kind", "get", "nodes", "--name", "operator-pair").split()))
    kindnet = get("pods", "-n", "kube-system", "-l", "app=kindnet")["items"]
    require(len(kindnet) == 2 and all(ready(p) for p in kindnet)
            and {p["spec"].get("nodeName") for p in kindnet} == {CONTROL, KIND_WORKER},
            "kindnet must run only on the two kind nodes")
    for name in ("unbounded-operator", "unbounded-net-controller"):
        rollout(get("deployment/" + name, "-n", SYSTEM), version)
    ds = get("daemonset/unbounded-net-node", "-n", SYSTEM)
    pods = get("pods", "-n", SYSTEM, "-l", "app.kubernetes.io/name=unbounded-net-node")
    rollout(ds, version, vm, pods["items"])
    return identity(sites(), nodes), vm


def network_status(address):
    raw = run("curl", "--fail", "--silent", "--noproxy", "*", "--max-time", "10",
              f"http://{address}:9998/status/json")
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError("invalid net-node status") from None


def report_gateway(vm):
    for address, remote in ((VM_IP, GW_NODE), (GW_IP, vm)):
        try:
            status = network_status(address)
        except RuntimeError:
            print(address, "net-node status unavailable")
            continue
        peers = status.get("peers") or []
        info = status.get("nodeInfo") or {}
        print(address, "gateway:", info.get("isGateway"), "site:", info.get("siteName"),
              "total peers:", len(peers), "error types:",
              [e.get("type") for e in status.get("nodeErrors") or []])
        matches = [p for p in peers if p.get("name") in (remote, remote + "/assignment/gw-main")]
        print(address, "matching peers:", len(matches))
        for peer in matches:
            tunnel = peer.get("tunnel") or {}
            health = peer.get("healthCheck") or {}
            print(address, "protocol:", tunnel.get("protocol"), "interface:", tunnel.get("interface"),
                  "health enabled:", health.get("enabled"), "state:", health.get("status"),
                  "rx bytes:", tunnel.get("rxBytes"), "tx bytes:", tunnel.get("txBytes"))


def check_health_route(ssh):
    endpoint = str(ip_network(os.environ["PAIR_GATEWAY_CIDR"])[1])
    route = run(*ssh, "ip", "-4", "route", "get", endpoint, timeout=10).split()
    require(any(key == "dev" and value == "unbounded0" for key, value in zip(route, route[1:])),
            "VM gateway health route bypasses unbounded0")


def check_vm_network(vm):
    # Query the host-network agent directly, not a controller cache or kindnet.
    status = network_status(VM_IP)
    info = status.get("nodeInfo") or {}
    require(info.get("name") == vm and info.get("siteName") == "default",
            "net-node status did not identify the VM and Site")
    count = (status.get("routingTable") or {}).get("managedRouteCount", 0)
    require(type(count) is int and count > 0, "VM net-node reports no installed managed routes")
    gateways = [p for p in status.get("peers") or [] if p.get("peerType") == "gateway"]
    require(gateways, "VM net-node: no gateway peer")
    expected = [p for p in gateways if p.get("name") == GW_NODE and p.get("siteName") == "gateway"]
    require(expected, "VM net-node: unexpected gateway name or Site")
    connected = [p for p in expected if (p.get("tunnel") or {}).get("interface")]
    require(connected, "VM net-node: missing tunnel interface for dedicated gateway")
    connected = [p for p in connected if p["tunnel"].get("protocol") == "WireGuard"]
    require(connected, "VM net-node: expected WireGuard for the VM gateway assignment")
    for peer in connected:
        health = peer.get("healthCheck") or {}
        if health.get("enabled") and health.get("status", "").lower() == "up":
            return
    raise RuntimeError("VM net-node: dedicated gateway health check is not up")


def probe(phase, remote_ip, service_ip):
    # Kubelet runs this locally; the API server need not stream exec to the VM.
    return ["sh", "-c", """
rc=0
if ! answer=$(nslookup -type=A kubernetes.default.svc.cluster.local. 2>/dev/null); then
    echo DNS_LOOKUP_FAILED
    rc=11
elif ! printf '%s\\n' "$answer" | awk -v ip="$1" '$NF == ip { found=1 } END { exit !found }'; then
    echo DNS_WRONG_ADDRESS
    rc=11
fi
if ! body=$(wget -T 5 -qO- "http://$2:8080/") || [ "$body" != "$3" ]; then
    echo HTTP_FAILED
    rc=12
fi
exit "$rc"
""", "probe", service_ip, remote_ip, phase]


def workloads(phase, vm, ssh):
    # Fresh Pods per phase ensure both nodes can still set up Pod networking.
    for role, node, command in (
        ("server", CONTROL, ["sh", "-ec", f"mkdir /www; echo {phase} > /www/index.html; exec httpd -f -p 8080 -h /www"]),
        ("client", vm, ["sleep", "600"]),
    ):
        name = role + "-" + phase
        pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": "default"},
               "spec": {"nodeName": node, "hostNetwork": False, "restartPolicy": "Never",
                        "automountServiceAccountToken": False,
                        "containers": [{"name": role, "image": "busybox:1.36.1", "command": command}]}}
        if role == "client":
            service_ip = get("service/kubernetes", "-n", "default")["spec"]["clusterIP"]
            pod["spec"]["containers"][0]["readinessProbe"] = {
                "exec": {"command": probe(phase, remote_ip, service_ip)},
                "periodSeconds": 5, "timeoutSeconds": 15}
        kubectl("create", "-f", "-", stdin=json.dumps(pod))
        try:
            kubectl("wait", "-n", "default", "--for=condition=Ready", "pod/" + name,
                    "--timeout=180s", timeout=190)
        except RuntimeError:
            events = get("events", "-n", "default", "--field-selector", f"involvedObject.name={name}")
            for event in events["items"]:
                for marker in ("DNS_LOOKUP_FAILED", "DNS_WRONG_ADDRESS", "HTTP_FAILED"):
                    if marker in event.get("message", ""):
                        print(f"{name}: {marker}", flush=True)
            raise
        live = get("pod/" + name, "-n", "default")
        pool = CONTROL_POOL if role == "server" else os.environ["PAIR_WORKER_CIDR"]
        require(live["spec"]["nodeName"] == node and not live["spec"].get("hostNetwork")
                and ready(live) and ip_address(live["status"]["podIP"]) in ip_network(pool),
                f"invalid {role} placement, Pod IP or readiness")
        if role == "server":
            remote_ip = live["status"]["podIP"]

    def gateway_ready():
        check_health_route(ssh)
        check_vm_network(vm)

    wait(gateway_ready, seconds=600)


def install(cli, config):
    nodes = {n["metadata"]["name"]: n for n in get("nodes")["items"]}
    require(set(nodes) == {CONTROL, KIND_WORKER}, "expected fresh two-node kind cluster")
    check_node(nodes[CONTROL], "cluster", CONTROL_IP, CONTROL_POOL)
    check_node(nodes[KIND_WORKER], "cluster", KIND_IP, KIND_POOL)
    # Restrict kindnet before VM registration so it never writes a CNI config there.
    kubectl("label", "nodes", CONTROL, KIND_WORKER, "pair-kindnet=true", "--overwrite")
    kubectl("patch", "daemonset/kindnet", "-n", "kube-system", "--type=merge", "-p",
            json.dumps({"spec": {"template": {"spec": {"nodeSelector": {"pair-kindnet": "true"}}}}}))
    kubectl("rollout", "status", "daemonset/kindnet", "-n", "kube-system", "--timeout=120s", timeout=130)
    run(cli, "install", "--kubeconfig", config, timeout=600)
    # The two kind nodes share a Site, separate from the VM on the same bridge.
    run(cli, "site", "init", "--kubeconfig", config, "--name", "default",
        "--cluster-node-cidr", "192.168.100.0/29", "--node-cidr", VM_IP + "/32",
        "--cluster-pod-cidr", "10.244.0.0/23", "--pod-cidr", INITIAL_WORKER_POOL,
        "--manage-cni-plugin=false", timeout=180)
    # Both guests use Unbounded CNI; Kubernetes allocates all four Pod CIDRs.
    kubectl("patch", "sites.unbounded-cloud.io/default", "--type=json", "-p", json.dumps([
        {"op": "add", "path": "/spec/podCidrAssignments/0/assignmentEnabled", "value": False},
        {"op": "replace", "path": "/spec/manageCniPlugin", "value": True},
    ]))
    kubectl("create", "-f", "-", stdin=json.dumps({
        "apiVersion": "unbounded-cloud.io/v1alpha3", "kind": "Site",
        "metadata": {"name": "gateway", "labels": {"unbounded-cloud.io/site": "gateway"}},
        "spec": {"nodeCidrs": [GW_IP + "/32"], "manageCniPlugin": True,
                 "podCidrAssignments": [{"assignmentEnabled": False, "cidrBlocks": [INITIAL_GATEWAY_POOL]}]},
    }))
    # All Sites are on-link. Keep their node addresses out of the overlay
    # without creating a direct Pod mesh that bypasses the gateway.
    kubectl("create", "-f", "-", stdin=json.dumps({
        "apiVersion": "net.unbounded-cloud.io/v1alpha1", "kind": "SitePeering",
        "metadata": {"name": "vm-bridge"},
        "spec": {"sites": ["cluster", "default", "gateway"], "meshNodes": False},
    }))
    # The kind nodes share the gateway's bridge but cannot terminate overlay
    # tunnels without neighbor sysctls. Keep the worker leg on WireGuard.
    for site, protocol in (("cluster", "None"), ("default", "WireGuard")):
        kubectl("patch", f"sitegatewaypoolassignments.net.unbounded-cloud.io/{site}", "--type=merge",
                "-p", json.dumps({"spec": {"tunnelProtocol": protocol}}))
    # The CLI creates an External pool, but kind has no routable public gateway.
    kubectl("patch", "gatewaypools.net.unbounded-cloud.io/gw-main", "--type=merge",
            "-p", json.dumps({"spec": {"type": "Internal"}}))
    sites()
    wait(lambda: get("clusterrolebinding/unbounded-bootstrapper-node-autoapprove"))
    wait(lambda: get("deployment/machina-controller", "-n", SYSTEM))
    kubectl("rollout", "status", "-n", SYSTEM, "deployment/machina-controller",
            "--timeout=300s", timeout=310)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["install", "before", "upgrade", "after"])
    phase = parser.parse_args().phase
    root = Path(os.environ["RUNNER_TEMP"])
    config = os.environ["KUBECONFIG"]
    require(config and os.pathsep not in config and kubectl("config", "current-context") == "kind-operator-pair",
            "expected dedicated kind-operator-pair kubeconfig")
    version = json.loads(kubectl("version", "-o", "json"))["serverVersion"]["gitVersion"]
    require(version.startswith("v1.35."), "expected Kubernetes 1.35")
    state = root / "operator-pair.json"
    if phase == "install":
        install(root / SOURCE / "kubectl-unbounded", config)
        return
    if phase == "upgrade":
        check_identity(json.loads(state.read_text()), wait(lambda: snapshot(SOURCE), seconds=600)[0])
        run(root / TARGET / "kubectl-unbounded", "install", "--kubeconfig", config,
            "--timeout=600s", timeout=630)
        return
    tag = SOURCE if phase == "before" else TARGET
    current, vm = wait(lambda: snapshot(tag), seconds=600)
    if phase == "after":
        check_identity(json.loads(state.read_text()), current)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent" / "e2e-kind"))
    import e2e as harness

    workloads(phase, vm, ["ssh", *harness.SSH_OPTS, harness.SSH_TARGET])
    check_identity(current, wait(lambda: snapshot(tag), seconds=600)[0])
    if phase == "before":
        state.write_text(json.dumps(current))
    print(f"{phase}: {tag} qualified on Kubernetes {version}, worker {vm}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
