# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
import unittest
from unittest.mock import patch

import guest_upgrade as guest


class GuestTest(unittest.TestCase):
    def test_active_daemon_must_match_both_version_and_digest(self):
        digest = "sha256:" + "a" * 64
        for tag, sha in (("v0.30.0", "a"), ("v0.32.0", "b"), ("v0.32.0", "a")):
            output = f"unbounded-agent {tag} (commit: abc, built: now)\n{sha * 64}  /proc/123/exe"
            with patch.object(guest, "run", return_value=output):
                if tag == "v0.32.0" and sha == "a":
                    self.assertEqual(guest.active(["ssh"], tag, digest), {"version": tag, "digest": digest})
                else:
                    with self.assertRaises(RuntimeError):
                        guest.active(["ssh"], "v0.32.0", digest)

    def test_failed_preflight_stops_activation(self):
        commands = []

        def transport(*args, **kwargs):
            commands.append(args[-1])
            if "--preflight" in args[-1]:
                raise RuntimeError("preflight")

        with (patch.object(guest, "run", transport), patch.object(guest, "ssh", return_value=["ssh", "worker"]),
              self.assertRaisesRegex(RuntimeError, "preflight")):
            guest.upgrade_guest("worker", Path(__file__))
        self.assertFalse(any(cmd.endswith(" agent-upgrade") for cmd in commands))
