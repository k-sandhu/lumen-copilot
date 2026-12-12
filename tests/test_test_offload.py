"""Unit tests for private LAN test offload runner (issue #1107)."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "test_offload.py"

SPEC = importlib.util.spec_from_file_location("test_offload", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
import sys

sys.modules["test_offload"] = MOD
SPEC.loader.exec_module(MOD)


class OffloadConfigTests(unittest.TestCase):
    def test_loads_priority_order_from_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env.offload.local"
            env_file.write_text(
                "\n".join(
                    [
                        "OFFLOAD_HOSTS=laptop1, workstation",
                        "OFFLOAD_CONNECT_TIMEOUT_SECONDS=3",
                        "OFFLOAD_HOST_LAPTOP1_SSH=alice@192.168.1.20",
                        "OFFLOAD_HOST_LAPTOP1_PORT=2222",
                        "OFFLOAD_HOST_LAPTOP1_DIR=~/work/lumen",
                        "OFFLOAD_HOST_WORKSTATION_SSH=bob@10.0.0.5",
                    ]
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = MOD.load_config(Path(tmp))
            self.assertTrue(cfg.require_private_network)
            self.assertEqual(cfg.connect_timeout_seconds, 3)
            self.assertEqual([h.name for h in cfg.hosts], ["laptop1", "workstation"])
            self.assertEqual(cfg.hosts[0].ssh_target, "alice@192.168.1.20")
            self.assertEqual(cfg.hosts[0].port, 2222)
            self.assertEqual(cfg.hosts[0].remote_dir, "~/work/lumen")
            self.assertEqual(cfg.hosts[1].port, 22)

    def test_never_loads_committed_example_file_automatically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env.offload.example").write_text(
                "OFFLOAD_HOSTS=laptop1\nOFFLOAD_HOST_LAPTOP1_SSH=dev@192.168.1.10\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = MOD.load_config(Path(tmp))
            self.assertEqual(cfg.hosts, ())

    def test_gitignore_ignores_offload_local_and_allows_example(self) -> None:
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".env.*", gitignore)
        self.assertIn("!.env.offload.example", gitignore)


class PrivateNetworkGuardTests(unittest.TestCase):
    def test_allows_rfc1918_and_tailscale_ips(self) -> None:
        for target in (
            "dev@192.168.1.50",
            "dev@10.20.30.40",
            "dev@172.16.5.4",
            "dev@100.88.12.3",
            "127.0.0.1",
        ):
            ok, _ = MOD.is_allowed_private_host(target)
            self.assertTrue(ok, f"expected private target allowed: {target}")

    def test_blocks_public_ips_and_public_resolved_domains(self) -> None:
        for target in ("dev@8.8.8.8", "1.1.1.1", "user@203.0.113.10"):
            ok, reason = MOD.is_allowed_private_host(target)
            self.assertFalse(ok, f"expected public target blocked: {target}")
            self.assertIn("public IP", reason)

        def fake_public_dns(host: str, port: object):
            return [(2, 1, 6, "", ("93.184.216.34", 0))]

        ok, reason = MOD.is_allowed_private_host("dev@example.com", resolver=fake_public_dns)
        self.assertFalse(ok)
        self.assertIn("93.184.216.34", reason)

    def test_allows_unresolved_mdns_local_and_rejects_unresolved_public_fqdn(self) -> None:
        def fake_fail_dns(host: str, port: object):
            raise OSError("not found")

        ok_local, _ = MOD.is_allowed_private_host("dev@my-laptop.local", resolver=fake_fail_dns)
        self.assertTrue(ok_local)

        ok_alias, _ = MOD.is_allowed_private_host("my-laptop", resolver=fake_fail_dns)
        self.assertTrue(ok_alias)

        ok_fqdn, _ = MOD.is_allowed_private_host("dev@runner.example.com", resolver=fake_fail_dns)
        self.assertFalse(ok_fqdn)


class SyncExclusionAndRoutingTests(unittest.TestCase):
    def test_excludes_secret_env_and_key_files(self) -> None:
        self.assertFalse(MOD.is_syncable_repo_path(".env"))
        self.assertFalse(MOD.is_syncable_repo_path(".env.offload.local"))
        self.assertFalse(MOD.is_syncable_repo_path("backend/.env.prod"))
        self.assertFalse(MOD.is_syncable_repo_path("certs/private.pem"))
        self.assertFalse(MOD.is_syncable_repo_path("certs/id_ed25519.key"))
        self.assertFalse(MOD.is_syncable_repo_path("node_modules/pkg/index.js"))

        self.assertTrue(MOD.is_syncable_repo_path(".env.example"))
        self.assertTrue(MOD.is_syncable_repo_path(".env.offload.example"))
        self.assertTrue(MOD.is_syncable_repo_path("backend/app/main.py"))

    def test_classifies_changed_paths_minimally(self) -> None:
        self.assertEqual(MOD.classify_changed_paths(["README.md", "docs/specs/0001.md"]), [])
        self.assertEqual(MOD.classify_changed_paths(["backend/app/main.py"]), ["backend"])
        self.assertEqual(MOD.classify_changed_paths(["frontend/src/App.tsx"]), ["frontend"])
        self.assertEqual(MOD.classify_changed_paths(["contracts/openapi.yaml"]), ["backend", "frontend"])
        self.assertEqual(MOD.classify_changed_paths(["sandbox_runner/lumen_sandbox_runner/auth.py"]), ["sandbox-runner"])
        self.assertEqual(MOD.classify_changed_paths(["docker-compose.yml"]), ["infra"])
        self.assertEqual(MOD.classify_changed_paths(["docs/qa/cases.json"]), ["qa-tracking"])

    def test_selects_first_reachable_host_by_priority(self) -> None:
        cfg = MOD.OffloadConfig(
            hosts=(
                MOD.OffloadHost(name="laptop1", ssh_target="dev@192.168.1.10"),
                MOD.OffloadHost(name="laptop2", ssh_target="dev@192.168.1.11"),
            )
        )
        with mock.patch.object(
            MOD,
            "probe_host",
            side_effect=[(False, "timeout"), (True, "reachable")],
        ):
            selected, report = MOD.select_first_reachable_host(cfg)
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.name, "laptop2")
        self.assertEqual(len(report), 2)


if __name__ == "__main__":
    unittest.main()
