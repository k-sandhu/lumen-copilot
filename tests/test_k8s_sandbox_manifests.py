"""Offline validation tests for hardened Kubernetes sandbox manifests (Issue #1066, ADR-0038).

Runs cleanly under both ``pytest tests/test_k8s_sandbox_manifests.py`` and
``python -m unittest discover -s tests -p "test_*.py"`` (used by the root CI
``infra`` lane with stdlib Python only).
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

try:
    import yaml as _pyyaml
except ImportError:  # pragma: no cover - stdlib fallback in bare CI infra lane
    _pyyaml = None

ROOT = Path(__file__).resolve().parents[1]
OVERLAY_DIR = ROOT / "deploy" / "kubernetes" / "v1" / "overlays" / "sandbox-hardened"
_DIGEST_REF_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


# --- Minimal stdlib YAML subset parser (fallback when PyYAML is absent) ------


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val == "{}":
        return {}
    if val == "[]":
        return []
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        return val[1:-1]
    lowered = val.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in ("null", "~", ""):
        return None
    if re.fullmatch(r"-?[0-9]+", val):
        return int(val)
    return val


def _parse_block(lines: list[tuple[int, str]], start: int, min_indent: int) -> tuple[Any, int]:
    idx = start
    if idx >= len(lines):
        return {}, idx
    indent, text = lines[idx]
    if text.startswith("- ") or text == "-":
        items: list[Any] = []
        list_indent = indent
        while idx < len(lines):
            cur_indent, cur_text = lines[idx]
            if cur_indent < list_indent:
                break
            if cur_indent != list_indent or not (cur_text.startswith("- ") or cur_text == "-"):
                break
            rest = cur_text[2:].strip() if cur_text.startswith("- ") else ""
            idx += 1
            if not rest:
                child, idx = _parse_block(lines, idx, list_indent + 1)
                items.append(child)
            elif ":" in rest and not (
                (rest.startswith('"') and rest.endswith('"'))
                or (rest.startswith("'") and rest.endswith("'"))
            ):
                key_part, _, val_part = rest.partition(":")
                item_indent = list_indent + 2
                item_dict: dict[str, Any] = {}
                key = _parse_scalar(key_part)
                if val_part.strip():
                    item_dict[str(key)] = _parse_scalar(val_part)
                else:
                    child, idx = _parse_block(lines, idx, item_indent + 1)
                    item_dict[str(key)] = child
                # Collect sibling keys indented at item_indent.
                while idx < len(lines) and lines[idx][0] == item_indent and not lines[idx][
                    1
                ].startswith("- "):
                    s_key_raw, _, s_val_raw = lines[idx][1].partition(":")
                    idx += 1
                    s_key = str(_parse_scalar(s_key_raw))
                    if s_val_raw.strip():
                        item_dict[s_key] = _parse_scalar(s_val_raw)
                    else:
                        child, idx = _parse_block(lines, idx, item_indent + 1)
                        item_dict[s_key] = child
                items.append(item_dict)
            else:
                items.append(_parse_scalar(rest))
        return items, idx

    mapping: dict[str, Any] = {}
    map_indent = indent
    while idx < len(lines):
        cur_indent, cur_text = lines[idx]
        if cur_indent < min_indent or cur_indent != map_indent:
            break
        if cur_text.startswith("- "):
            break
        key_raw, sep, val_raw = cur_text.partition(":")
        if not sep:
            raise ValueError(f"Expected key: value in YAML line: {cur_text!r}")
        idx += 1
        key = str(_parse_scalar(key_raw))
        if val_raw.strip():
            mapping[key] = _parse_scalar(val_raw)
        else:
            if idx < len(lines) and lines[idx][0] > map_indent:
                child, idx = _parse_block(lines, idx, map_indent + 1)
                mapping[key] = child
            else:
                mapping[key] = None
    return mapping, idx


def _stdlib_load_yaml_docs(text: str) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    chunks = re.split(r"(?m)^---\s*$", text)
    for chunk in chunks:
        lines: list[tuple[int, str]] = []
        for raw_line in chunk.splitlines():
            cleaned = _strip_comment(raw_line)
            if not cleaned.strip():
                continue
            indent = len(cleaned) - len(cleaned.lstrip(" "))
            lines.append((indent, cleaned.strip()))
        if not lines:
            continue
        parsed, next_idx = _parse_block(lines, 0, lines[0][0])
        if next_idx != len(lines):
            raise ValueError(f"Unparsed YAML trailing lines starting at: {lines[next_idx]!r}")
        if isinstance(parsed, dict):
            docs.append(parsed)
    return docs


def load_yaml_documents(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8")
    if _pyyaml is not None:
        return [doc for doc in _pyyaml.safe_load_all(raw) if isinstance(doc, dict)]
    return _stdlib_load_yaml_docs(raw)


class K8sSandboxManifestsContract(unittest.TestCase):
    """Verify every manifest in deploy/kubernetes/v1/overlays/sandbox-hardened/."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.kustomization_path = OVERLAY_DIR / "kustomization.yaml"
        cls.yaml_files = sorted(OVERLAY_DIR.glob("*.yaml"))
        cls.all_docs: list[dict[str, Any]] = []
        cls.docs_by_file: dict[str, list[dict[str, Any]]] = {}
        for path in cls.yaml_files:
            docs = load_yaml_documents(path)
            cls.docs_by_file[path.name] = docs
            if path.name != "kustomization.yaml":
                cls.all_docs.extend(docs)

    def _find_docs(self, kind: str, *, namespace: str | None = None) -> list[dict[str, Any]]:
        matches = [doc for doc in self.all_docs if doc.get("kind") == kind]
        if namespace is not None:
            matches = [
                doc for doc in matches if (doc.get("metadata") or {}).get("namespace") == namespace
            ]
        return matches

    def test_overlay_directory_and_kustomization_reference_all_manifests(self) -> None:
        self.assertTrue(self.kustomization_path.is_file(), "kustomization.yaml missing")
        (kustomization,) = self.docs_by_file["kustomization.yaml"]
        self.assertEqual(kustomization["kind"], "Kustomization")
        resources = kustomization["resources"]
        self.assertIsInstance(resources, list)
        self.assertGreaterEqual(len(resources), 5)
        for rel in resources:
            target = OVERLAY_DIR / rel
            self.assertTrue(target.is_file(), f"kustomization resource missing: {rel}")
        # Every non-kustomization YAML file in the overlay is wired into kustomization.yaml.
        on_disk = {p.name for p in self.yaml_files if p.name != "kustomization.yaml"}
        self.assertEqual(set(resources), on_disk)

    def test_stdlib_fallback_parser_matches_pyyaml_when_available(self) -> None:
        if _pyyaml is None:
            self.skipTest("PyYAML not installed in bare stdlib environment")
        for path in self.yaml_files:
            raw = path.read_text(encoding="utf-8")
            pyyaml_docs = [doc for doc in _pyyaml.safe_load_all(raw) if isinstance(doc, dict)]
            stdlib_docs = _stdlib_load_yaml_docs(raw)
            self.assertEqual(
                stdlib_docs,
                pyyaml_docs,
                f"stdlib fallback YAML parser diverged from PyYAML on {path.name}",
            )

    def test_sandbox_namespace_enforces_pod_security_restricted(self) -> None:
        namespaces = self._find_docs("Namespace")
        sandbox_ns = [ns for ns in namespaces if ns["metadata"]["name"] == "lumen-sandboxes"]
        self.assertEqual(len(sandbox_ns), 1, "dedicated lumen-sandboxes Namespace must exist")
        labels = sandbox_ns[0]["metadata"]["labels"]
        self.assertEqual(labels["pod-security.kubernetes.io/enforce"], "restricted")
        self.assertEqual(labels["pod-security.kubernetes.io/audit"], "restricted")
        self.assertEqual(labels["pod-security.kubernetes.io/warn"], "restricted")

    def test_runtime_classes_gvisor_and_kata_exist_and_never_use_runc(self) -> None:
        rcs = {doc["metadata"]["name"]: doc for doc in self._find_docs("RuntimeClass")}
        self.assertIn("gvisor", rcs, "gvisor RuntimeClass must exist")
        self.assertIn("kata", rcs, "kata RuntimeClass must exist")

        for name, expected_handler in (("gvisor", "gvisor"), ("kata", "kata")):
            rc = rcs[name]
            self.assertEqual(rc["apiVersion"], "node.k8s.io/v1")
            self.assertEqual(rc["handler"], expected_handler)
            self.assertNotIn(rc["handler"], ("", "runc", "crun", "default"))
            scheduling = rc["scheduling"]
            self.assertEqual(scheduling["nodeSelector"]["kubernetes.io/os"], "linux")
            self.assertEqual(scheduling["nodeSelector"]["lumen.dev/sandbox-pool"], "true")
            self.assertTrue(
                any(
                    t["key"] == "lumen.dev/workload"
                    and t["value"] == "sandbox"
                    and t["effect"] == "NoSchedule"
                    for t in scheduling["tolerations"]
                ),
                f"RuntimeClass {name} must tolerate dedicated sandbox node taint",
            )

    def test_network_policies_strictly_deny_all_egress_and_lateral_movement_in_sandboxes(
        self,
    ) -> None:
        sandbox_nps = self._find_docs("NetworkPolicy", namespace="lumen-sandboxes")
        self.assertGreaterEqual(len(sandbox_nps), 1)

        # Must have a namespace-wide default-deny policy covering BOTH Ingress and Egress.
        default_deny = [
            np
            for np in sandbox_nps
            if np["spec"].get("podSelector") == {}
            and set(np["spec"].get("policyTypes") or []) == {"Ingress", "Egress"}
            and np["spec"].get("ingress") == []
            and np["spec"].get("egress") == []
        ]
        self.assertEqual(
            len(default_deny),
            1,
            "lumen-sandboxes must enforce a namespace-wide default-deny Ingress+Egress policy",
        )
        # Documented denial covers IMDS endpoints (AC-2).
        denied_annotation = (default_deny[0]["metadata"].get("annotations") or {}).get(
            "lumen.dev/denied-egress", ""
        )
        for imds in ("169.254.169.254", "169.254.170.2", "fd00:ec2::254"):
            self.assertIn(imds, denied_annotation)

        # NO NetworkPolicy in lumen-sandboxes may ever open ANY egress or ingress rule
        # (blocks internet, DNS, RFC-1918, K8s API, Lumen services, IMDS, and lateral pod traffic).
        for np in sandbox_nps:
            name = np["metadata"]["name"]
            spec = np["spec"]
            self.assertIn("Egress", spec["policyTypes"], f"{name} must declare Egress policyType")
            self.assertEqual(
                spec.get("egress", []),
                [],
                f"NetworkPolicy {name} in lumen-sandboxes must not permit any egress",
            )
            self.assertEqual(
                spec.get("ingress", []),
                [],
                f"NetworkPolicy {name} in lumen-sandboxes must not permit pod-to-pod ingress",
            )

        # Control-plane controller policy (if present) must live outside lumen-sandboxes and
        # target ONLY the explicitly labeled sandbox controller.
        controller_nps = self._find_docs("NetworkPolicy", namespace="lumen")
        self.assertEqual(len(controller_nps), 1)
        ctrl_spec = controller_nps[0]["spec"]
        self.assertEqual(
            ctrl_spec["podSelector"]["matchLabels"]["lumen.dev/role"], "sandbox-controller"
        )
        self.assertEqual(ctrl_spec["policyTypes"], ["Ingress"])

    def test_rbac_is_namespace_scoped_least_privilege_with_no_clusterrole_or_secrets(self) -> None:
        self.assertEqual(self._find_docs("ClusterRole"), [], "ClusterRole is strictly forbidden")
        self.assertEqual(
            self._find_docs("ClusterRoleBinding"), [], "ClusterRoleBinding is strictly forbidden"
        )
        self.assertEqual(
            self._find_docs("Secret"), [], "inline Secret manifests are strictly forbidden"
        )

        # Execution ServiceAccount in lumen-sandboxes has automountServiceAccountToken=false
        # and zero RoleBindings referencing it.
        exec_sas = self._find_docs("ServiceAccount", namespace="lumen-sandboxes")
        self.assertEqual(len(exec_sas), 1)
        self.assertEqual(exec_sas[0]["metadata"]["name"], "lumen-sandbox-exec")
        self.assertIs(exec_sas[0].get("automountServiceAccountToken"), False)

        # Runner Role is strictly inside lumen-sandboxes.
        roles = self._find_docs("Role")
        self.assertEqual(len(roles), 1)
        role = roles[0]
        self.assertEqual(role["metadata"]["namespace"], "lumen-sandboxes")
        forbidden_resources = {
            "*",
            "secrets",
            "configmaps",
            "nodes",
            "serviceaccounts",
            "pods/ephemeralcontainers",
            "roles",
            "rolebindings",
        }
        forbidden_verbs = {"*", "update", "patch", "escalate", "bind", "impersonate"}
        allowed_resources: set[str] = set()
        for rule in role["rules"]:
            self.assertNotIn("*", rule["apiGroups"])
            for res in rule["resources"]:
                self.assertNotIn(res, forbidden_resources, f"Role must not grant access to {res}")
                allowed_resources.add(res)
            for verb in rule["verbs"]:
                self.assertNotIn(verb, forbidden_verbs, f"Role must not grant verb {verb}")
        self.assertEqual(allowed_resources, {"pods", "pods/exec", "pods/log"})

        # RoleBinding scopes strictly to lumen-sandboxes and binds only lumen-sandbox-runner.
        bindings = self._find_docs("RoleBinding")
        self.assertEqual(len(bindings), 1)
        binding = bindings[0]
        self.assertEqual(binding["metadata"]["namespace"], "lumen-sandboxes")
        self.assertEqual(binding["roleRef"]["kind"], "Role")
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
        subjects = binding["subjects"]
        self.assertEqual(len(subjects), 1)
        self.assertEqual(subjects[0]["name"], "lumen-sandbox-runner")
        self.assertEqual(subjects[0]["namespace"], "lumen")

    def test_resource_quota_and_limit_range_bound_sandbox_namespace(self) -> None:
        quotas = self._find_docs("ResourceQuota", namespace="lumen-sandboxes")
        self.assertEqual(len(quotas), 1)
        hard = quotas[0]["spec"]["hard"]
        for key in (
            "pods",
            "requests.cpu",
            "limits.cpu",
            "requests.memory",
            "limits.memory",
            "requests.ephemeral-storage",
            "limits.ephemeral-storage",
        ):
            self.assertIn(key, hard, f"ResourceQuota missing {key}")
        for zero_key in (
            "persistentvolumeclaims",
            "secrets",
            "services",
            "services.loadbalancers",
            "services.nodeports",
        ):
            self.assertEqual(str(hard.get(zero_key)), "0", f"{zero_key} quota must be 0")

        limit_ranges = self._find_docs("LimitRange", namespace="lumen-sandboxes")
        self.assertEqual(len(limit_ranges), 1)
        by_type = {entry["type"]: entry for entry in limit_ranges[0]["spec"]["limits"]}
        self.assertIn("Container", by_type)
        self.assertIn("Pod", by_type)
        for dim in ("cpu", "memory", "ephemeral-storage"):
            self.assertIn(dim, by_type["Container"]["max"])
            self.assertIn(dim, by_type["Container"]["default"])
            self.assertIn(dim, by_type["Pod"]["max"])

    def test_runner_deployment_and_configmap_are_hardened_and_default_disabled(self) -> None:
        deployments = self._find_docs("Deployment")
        self.assertEqual(len(deployments), 1)
        dep = deployments[0]
        self.assertEqual(dep["metadata"]["name"], "lumen-sandbox-runner")
        self.assertEqual(dep["metadata"]["namespace"], "lumen")
        # Default disabled until operator canary passes (ADR-0038 §2).
        self.assertEqual(dep["spec"]["replicas"], 0)

        pod_spec = dep["spec"]["template"]["spec"]
        self.assertIs(pod_spec["automountServiceAccountToken"], False)
        self.assertIs(pod_spec["enableServiceLinks"], False)
        self.assertIs(pod_spec["hostNetwork"], False)
        self.assertIs(pod_spec["hostPID"], False)
        self.assertIs(pod_spec["hostIPC"], False)
        self.assertIs(pod_spec["securityContext"]["runAsNonRoot"], True)
        self.assertEqual(pod_spec["securityContext"]["seccompProfile"]["type"], "RuntimeDefault")

        container = pod_spec["containers"][0]
        self.assertRegex(container["image"], _DIGEST_REF_RE)
        csc = container["securityContext"]
        self.assertIs(csc["allowPrivilegeEscalation"], False)
        self.assertIs(csc["readOnlyRootFilesystem"], True)
        self.assertIs(csc["runAsNonRoot"], True)
        self.assertIs(csc["privileged"], False)
        self.assertEqual(csc["capabilities"]["drop"], ["ALL"])
        self.assertEqual(csc["seccompProfile"]["type"], "RuntimeDefault")
        token_env = next(e for e in container["env"] if e["name"] == "SANDBOX_RUNNER_TOKEN")
        self.assertIs(token_env["valueFrom"]["secretKeyRef"]["optional"], False)

        (cm,) = self._find_docs("ConfigMap")
        data = cm["data"]
        self.assertEqual(data["SANDBOX_BACKEND"], "kubernetes")
        self.assertEqual(data["SANDBOX_PROFILE"], "hardened")
        self.assertEqual(data["SANDBOX_K8S_NAMESPACE"], "lumen-sandboxes")
        self.assertEqual(data["SANDBOX_K8S_RUNTIME_CLASS"], "gvisor")
        self.assertEqual(data["SANDBOX_RUNTIME_PROFILE"], "python-data-science")
        self.assertRegex(data["SANDBOX_IMAGE"], _DIGEST_REF_RE)


if __name__ == "__main__":
    unittest.main()
