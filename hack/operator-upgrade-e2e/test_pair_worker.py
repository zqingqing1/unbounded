# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: Apache-2.0

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pair_worker


class WorkerTest(unittest.TestCase):
    def test_guest_pool_uses_kubernetes_allocation_and_rejects_overlap(self):
        self.assertEqual(pair_worker.guest_pool("10.244.4.0/24"), "10.244.4.0/24")
        self.assertEqual(pair_worker.guest_pool("10.244.2.0/24", "10.244.5.0/24"), "10.244.2.0/24")
        for invalid in ("10.244.0.0/24", "10.244.1.0/24", "10.244.5.0/24",
                        "10.244.4.0/25", "10.245.4.0/24", ""):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                pair_worker.guest_pool(invalid, "10.244.5.0/24")

    def setUp(self):
        env = patch.dict(os.environ, PAIR_SOURCE="v0.30.0")
        env.start()
        self.addCleanup(env.stop)
        folder = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name) / "config"
        self.config.write_text("original")

    def test_worker_receives_pinned_bootstrap_only_over_stdin(self):
        commands = []
        endpoint = "https://172.18.0.2:6443"
        script = f'#!/bin/bash\n  "ApiServer": "{endpoint}",\n# private data'

        def run(*args, **kwargs):
            commands.append((args, kwargs))
            if "set-cluster" in args:
                copy = Path(args[args.index("--kubeconfig") + 1])
                self.assertNotEqual(copy, self.config)
                self.assertEqual(copy.read_text(), "original")
                if os.name == "posix":
                    self.assertEqual(copy.stat().st_mode & 0o077, 0)
                copy.write_text("rewritten")
            if "manual-bootstrap" in args:
                self.assertEqual(Path(args[args.index("--kubeconfig") + 1]).read_text(), "rewritten")
                return script

        with patch.object(pair_worker, "run", run), patch.dict(os.environ, PAIR_SOURCE="v0.29.0"):
            pair_worker.bootstrap("cli", self.config, endpoint, ["ssh", "ubuntu@192.168.100.10"])
        self.assertEqual(self.config.read_text(), "original")
        self.assertEqual(list(self.config.parent.iterdir()), [self.config])
        render, ssh = commands[-2:]
        args = render[0]
        for flag, expected in (("--agent-version", "v0.29.0"), ("--site", "default"),
                               ("--node-ip", "192.168.100.10")):
            self.assertEqual(args[args.index(flag) + 1], expected)
        self.assertNotIn("private data", str(ssh[0]))
        self.assertEqual(ssh[1]["stdin"].strip(), script)

    def test_gateway_bootstrap_uses_its_own_machine_site_and_address(self):
        endpoint = "https://172.18.0.2:6443"
        with patch.object(pair_worker, "run", return_value=f'#!/bin/bash\n"ApiServer": "{endpoint}"') as run:
            pair_worker.bootstrap("cli", self.config, endpoint, ["ssh", "gateway"], gateway=True)
        args = run.call_args_list[1].args
        self.assertEqual(args[3], "operator-pair-gateway")
        self.assertEqual(args[args.index("--site") + 1], "gateway")
        self.assertEqual(args[args.index("--node-ip") + 1], "192.168.100.11")

    def test_refuse_to_send_loopback_config_or_unexpected_output(self):
        for output in ("#!/bin/bash\n# https://127.0.0.1:6443", "", "error https://172.18.0.2:6443"):
            with self.subTest(output=output), patch.object(pair_worker, "run", return_value=output) as run:
                with self.assertRaises(RuntimeError):
                    pair_worker.bootstrap("cli", self.config, "https://172.18.0.2:6443", ["ssh", "vm"])
                self.assertEqual(list(self.config.parent.iterdir()), [self.config])
                self.assertFalse(any(call.args[0] == "ssh" for call in run.call_args_list))
