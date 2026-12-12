"""Render and validate a Lumen Kubernetes profile without a cluster connection."""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from jsonschema import Draft7Validator

PROVIDERS = {
    "eks": ("aws", "service.beta.kubernetes.io/aws-load-balancer-scheme", "internal"),
    "aks": ("azurekv", "service.beta.kubernetes.io/azure-load-balancer-internal", "true"),
    "gke": ("gcpsm", "networking.gke.io/load-balancer-type", "Internal"),
}
PHASES = {
    "foundation": {
        "Namespace",
        "ServiceAccount",
        "ConfigMap",
        "Service",
        "NetworkPolicy",
        "SecretStore",
        "ExternalSecret",
    },
    "migrate": {"Job"},
    "runtime": {"Deployment", "HorizontalPodAutoscaler", "PodDisruptionBudget"},
}
WORKLOADS = {"lumen-frontend", "lumen-api", "lumen-worker", "lumen-media", "lumen-scheduler"}
RUNTIME_KEYS = {
    "DATABASE_URL",
    "REDIS_URL",
    "CELERY_BROKER_URL",
    "CELERY_RESULT_BACKEND",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "OPENSEARCH_USERNAME",
    "OPENSEARCH_PASSWORD",
    "OPENROUTER_API_KEY",
    "JWT_SECRET",
    "SECRETS_ENCRYPTION_KEY",
    "CHAT_PROMPT_CACHE_SCOPE_SECRET",
    "GDRIVE_OAUTH_CLIENT_ID",
    "GDRIVE_OAUTH_CLIENT_SECRET",
}
HTTPS_KEYS = {
    "S3_ENDPOINT_URL",
    "S3_PUBLIC_ENDPOINT_URL",
    "S3_CORS_ALLOWED_ORIGINS",
    "OPENSEARCH_URL",
    "CONNECTOR_OAUTH_REDIRECT_BASE_URL",
    "CONNECTOR_OAUTH_FRONTEND_RETURN_URL",
}
SECRET_TARGETS = {"lumen-runtime", "lumen-migrations", "lumen-frontend-tls"}
EXPECTED_SCALING = {"lumen-api": 4, "lumen-frontend": 4, "lumen-worker": 4, "lumen-media": 3}
PHASE_LABEL = "lumen.dev/phase"
PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
EXAMPLE_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in ("192.0.2.0/24", "198.51.100.0/24"))


class InvalidProfile(ValueError):
    """A profile fails a mandatory schema or deployment safety condition."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise InvalidProfile(message)


def render(profile: Path) -> str:
    return subprocess.run(
        ["kubectl", "kustomize", str(profile)], check=True, capture_output=True, encoding="utf-8"
    ).stdout


def phase_resources(documents: Iterable[dict], phase: str) -> list[dict]:
    return [doc for doc in documents if doc["metadata"].get("labels", {}).get(PHASE_LABEL) == phase]


def _private_cidr(cidr: str, allow_examples: bool) -> bool:
    try:
        network = ipaddress.IPv4Network(cidr)
    except ValueError:
        return False
    permitted = PRIVATE_NETWORKS + (EXAMPLE_NETWORKS if allow_examples else ())
    return any(network.subnet_of(private) for private in permitted)


def _private_service_settings(settings: dict) -> None:
    require(not (settings.keys() & RUNTIME_KEYS), "runtime credentials must not be in a ConfigMap")
    for key in HTTPS_KEYS:
        url = urlsplit(settings.get(key, ""))
        require(
            url.scheme == "https"
            and url.hostname
            and "." in url.hostname
            and not url.username
            and not url.password
            and not url.query
            and not url.fragment,
            f"{key} requires an explicit HTTPS URL",
        )
    fixed_settings = {
        "ENVIRONMENT": "production",
        "S3_CORS_MANAGED_EXTERNALLY": "true",
        "S3_INCOMPLETE_MULTIPART_CLEANUP_MANAGED_EXTERNALLY": "true",
        "AWS_EC2_METADATA_DISABLED": "true",
        "SANDBOX_ENABLED": "false",
        "AUDIT_DB_POOL_SIZE": "2",
    }
    for key, value in fixed_settings.items():
        require(settings.get(key) == value, f"{key} must be explicitly set to {value}")
    for key in ("AWS_DEFAULT_REGION", "S3_BUCKET", "OPENSEARCH_INDEX", "HTTPS_PROXY"):
        require(settings.get(key), f"missing mandatory service configuration {key}")


def _required_keys(container: dict, source: str, keys: set[str]) -> None:
    env = {item.get("name"): item for item in container.get("env", [])}
    for key in sorted(keys):
        ref = env.get(key, {}).get("valueFrom", {}).get("secretKeyRef", {})
        require(
            ref.get("name") == source
            and ref.get("key") == key
            and ref.get("optional", False) is False
            and "value" not in env[key],
            f"{key} must use a required Secret key in {source}",
        )


def _pod_security(pod: dict) -> None:
    require(
        pod.get("automountServiceAccountToken") is False
        and pod.get("serviceAccountName") == "lumen-app",
        "workload must use the tokenless application service account",
    )
    context = pod.get("securityContext", {})
    require(
        context.get("runAsNonRoot") is True
        and context.get("seccompProfile", {}).get("type") == "RuntimeDefault",
        "workload pod must meet the restricted security profile",
    )
    for container in pod.get("containers", []) + pod.get("initContainers", []):
        context = container.get("securityContext", {})
        require(
            context.get("allowPrivilegeEscalation") is False
            and context.get("readOnlyRootFilesystem") is True
            and context.get("capabilities", {}).get("drop") == ["ALL"],
            "containers must use the restricted security profile",
        )


def validate(documents: list[dict], provider: str, *, allow_examples: bool = False) -> None:
    require(provider in PROVIDERS, f"unsupported provider {provider}")
    selected_provider, lb_annotation, lb_value = PROVIDERS[provider]
    by_kind: dict[str, dict[str, dict]] = {}
    for document in documents:
        kind, metadata = document["kind"], document["metadata"]
        name = metadata["name"]
        require(kind != "Secret", "inline Secret is forbidden")
        phase = metadata.get("labels", {}).get(PHASE_LABEL)
        require(kind in PHASES.get(phase, set()), f"{kind}/{name} has an invalid release phase")
        require(
            (kind == "Namespace" and name == "lumen") or metadata.get("namespace") == "lumen",
            f"{kind}/{name} is not in namespace lumen",
        )
        items = by_kind.setdefault(kind, {})
        require(name not in items, f"duplicate {kind}/{name}")
        items[name] = document

    if not allow_examples:
        source = yaml.safe_dump_all(documents)
        placeholders = (
            "example.invalid",
            "lumen-example",
            "000000000000",
            "198.51.100.",
            "192.0.2.",
            "release-id",
        )
        require(
            not any(value in source for value in placeholders), "replace every example placeholder"
        )

    apps = by_kind.get("Deployment", {})
    require(apps.keys() == WORKLOADS, "only the five Lumen workloads are supported")
    scheduler = apps["lumen-scheduler"]["spec"]
    require(
        scheduler.get("replicas") == 1 and scheduler.get("strategy", {}).get("type") == "Recreate",
        "scheduler must be a Recreate singleton",
    )
    for name, workload in apps.items():
        pod = workload["spec"]["template"]["spec"]
        _pod_security(pod)
        containers = pod.get("containers", [])
        require(len(containers) == 1, f"{name} must have one foreground workload")
        container = containers[0]
        command = container.get("command", [])
        if name != "lumen-scheduler":
            require(
                "beat" not in command and "--beat" not in command and "-B" not in command,
                "a second scheduler cannot run alongside the singleton",
            )
        if name == "lumen-frontend":
            require(
                any(
                    volume.get("secret", {}).get("secretName") == "lumen-frontend-tls"
                    and volume["secret"].get("optional", False) is False
                    for volume in pod.get("volumes", [])
                ),
                "edge must require the TLS Secret",
            )
            continue
        require(
            command and command[0] in {"uvicorn", "celery"},
            f"{name} must bypass Compose entrypoint",
        )
        init = pod.get("initContainers", [])
        require(
            len(init) == 1 and init[0].get("command", [])[-2:] == ["/release/release.py", "check"],
            f"{name} must check the database revision",
        )
        _required_keys(init[0], "lumen-runtime", RUNTIME_KEYS)
        _required_keys(container, "lumen-runtime", RUNTIME_KEYS)
        if name == "lumen-scheduler":
            require(
                "beat" in command and "redbeat.RedBeatScheduler" in command,
                "the singleton must run RedBeat",
            )

    jobs = list(by_kind.get("Job", {}).values())
    require(len(jobs) == 1, "exactly one release migration Job is required")
    job_spec = jobs[0]["spec"]
    require(
        job_spec.get("parallelism") == job_spec.get("completions") == 1,
        "migration Job must run one completion at a time",
    )
    job_pod = job_spec["template"]["spec"]
    _pod_security(job_pod)
    migrator = job_pod["containers"]
    require(
        len(migrator) == 1
        and migrator[0].get("command", [])[-2:] == ["/release/release.py", "migrate"]
        and not migrator[0].get("envFrom")
        and len(migrator[0].get("env", [])) == 1,
        "migration Job may only run Alembic with its dedicated credential",
    )
    _required_keys(migrator[0], "lumen-migrations", {"MIGRATION_DATABASE_URL"})

    hpas = by_kind.get("HorizontalPodAutoscaler", {})
    pdbs = by_kind.get("PodDisruptionBudget", {})
    require(
        hpas.keys() == pdbs.keys() == EXPECTED_SCALING.keys(),
        "only scalable workloads may have HPA and PDB",
    )
    for name, maximum in EXPECTED_SCALING.items():
        hpa = hpas[name]["spec"]
        require(
            hpa.get("scaleTargetRef", {}).get("name") == name
            and 2 <= hpa.get("minReplicas", 0) <= hpa.get("maxReplicas", 0) <= maximum,
            f"{name} HPA exceeds the connection budget",
        )

    services = by_kind.get("Service", {})
    require(services.keys() == {"lumen-frontend", "lumen-api"}, "unexpected Service")
    edge = services["lumen-frontend"]
    edge_ports = edge["spec"].get("ports", [])
    require(
        edge["spec"].get("type") == "LoadBalancer"
        and edge["metadata"].get("annotations", {}).get(lb_annotation) == lb_value
        and edge_ports == [{"name": "https", "port": 443, "targetPort": "https"}],
        "edge must be a provider-internal TLS load balancer",
    )
    cidrs = edge["spec"].get("loadBalancerSourceRanges", [])
    require(
        cidrs and all(_private_cidr(cidr, allow_examples) for cidr in cidrs), "invalid edge CIDR"
    )
    require(services["lumen-api"]["spec"].get("type") == "ClusterIP", "API service must be private")
    for service in services.values():
        require(not service["spec"].get("externalIPs"), "external service IPs are forbidden")

    maps = by_kind.get("ConfigMap", {})
    settings = [doc["data"] for name, doc in maps.items() if name.startswith("lumen-settings-")]
    require(len(settings) == 1, "exactly one lumen-settings ConfigMap is required")
    _private_service_settings(settings[0])
    edge_config = [
        doc["data"]["edge.nginx"] for name, doc in maps.items() if name.startswith("lumen-edge-")
    ]
    require(len(edge_config) == 1, "exactly one edge configuration is required")
    routes = re.findall(
        r"location \^~ (/\S+) \{ proxy_pass http://lumen-api:8000; \}", edge_config[0]
    )
    require(
        set(routes) == {"/api/v1/", "/api/v2/", "/ws/chat/"}
        and edge_config[0].count("proxy_pass") == 3
        and "access_log off;" in edge_config[0],
        "edge may only proxy versioned API and chat WebSockets without access logging",
    )

    policies = by_kind.get("NetworkPolicy", {})
    app_label = "app.kubernetes.io/name"
    expected_egress_selectors = {
        "lumen-dns": {},
        "lumen-frontend": {"matchLabels": {app_label: "lumen-frontend"}},
        "lumen-backend-data": {
            "matchExpressions": [
                {
                    "key": app_label,
                    "operator": "In",
                    "values": ["lumen-api", "lumen-worker", "lumen-media"],
                }
            ]
        },
        "lumen-scheduler-data": {"matchLabels": {app_label: "lumen-scheduler"}},
        "lumen-migration-database": {"matchLabels": {app_label: "lumen-migrate"}},
    }
    for name, document in policies.items():
        spec = document["spec"]
        if spec.get("egress"):
            require(
                spec["podSelector"] == expected_egress_selectors.get(name),
                f"{name} must use the scoped egress selector",
            )
    backend_egress = policies.get("lumen-backend-data", {}).get("spec", {}).get("egress", [])
    scheduler_egress = policies.get("lumen-scheduler-data", {}).get("spec", {}).get("egress", [])
    migration_egress = (
        policies.get("lumen-migration-database", {}).get("spec", {}).get("egress", [])
    )
    require(
        len(scheduler_egress) == 2
        and scheduler_egress == backend_egress[:2]
        and migration_egress == scheduler_egress[:1],
        "scheduler egress is limited to DB and Redis",
    )
    deny = policies.get("lumen-default-deny", {}).get("spec", {})
    require(
        deny.get("podSelector") == {}
        and set(deny.get("policyTypes", [])) == {"Ingress", "Egress"}
        and deny.get("ingress") == deny.get("egress") == [],
        "namespace needs a default-deny policy",
    )
    for policy in policies.values():
        for direction, peer_key in (("ingress", "from"), ("egress", "to")):
            for rule in policy["spec"].get(direction, []):
                peers = rule.get(peer_key, [])
                require(
                    peers and rule.get("ports"), "network policy needs explicit peers and ports"
                )
                if policy["metadata"]["name"] == "lumen-dns":
                    require(
                        all(
                            port["port"] == 53 and not port.get("endPort") for port in rule["ports"]
                        ),
                        "namespace DNS egress may only access port 53",
                    )
                for peer in peers:
                    require(peer, "empty network peer permits unrestricted traffic")
                    block = peer.get("ipBlock")
                    if block is not None:
                        require(
                            _private_cidr(block["cidr"], allow_examples),
                            "public network CIDR forbidden",
                        )
    frontend_ingress = policies.get("lumen-frontend", {}).get("spec", {}).get("ingress", [])
    allowed_clients = {
        choice.get("ipBlock", {}).get("cidr")
        for rule in frontend_ingress
        for choice in rule.get("from", [])
    }
    require(allowed_clients == set(cidrs), "edge CIDRs must match the frontend NetworkPolicy")

    stores = by_kind.get("SecretStore", {})
    require(
        stores.keys() == {"lumen-secret-store"}, "exactly one namespaced SecretStore is required"
    )
    cloud = stores["lumen-secret-store"]["spec"]["provider"]
    require(cloud.keys() == {selected_provider}, "SecretStore provider must match the profile")
    auth = cloud[selected_provider]
    if provider == "eks":
        auth = auth.get("auth", {}).get("jwt", {})
    elif provider == "gke":
        auth = auth.get("auth", {}).get("workloadIdentity", {})
    else:
        require(auth.get("authType") == "WorkloadIdentity", "AKS must use Workload Identity")
    require(
        auth.get("serviceAccountRef", {}).get("name") == "lumen-secret-reader",
        "SecretStore must use the scoped reader identity",
    )
    targets = by_kind.get("ExternalSecret", {})
    require(targets.keys() == SECRET_TARGETS, "all three external Secret bundles are mandatory")
    for name, target in targets.items():
        spec = target["spec"]
        require(
            spec.get("secretStoreRef") == {"kind": "SecretStore", "name": "lumen-secret-store"}
            and spec.get("target", {}).get("name") == name,
            f"invalid ExternalSecret routing for {name}",
        )

    if not allow_examples:
        for workload in [*apps.values(), *jobs]:
            pod = workload["spec"]["template"]["spec"]
            for container in pod.get("containers", []) + pod.get("initContainers", []):
                require(
                    re.search(r"@sha256:[a-f0-9]{64}$", container["image"]),
                    "all release images must use immutable SHA-256 digests",
                )


def schema_check(documents: list[dict], schema_dir: Path) -> None:
    """Use cached strict Kubernetes JSON Schemas and ESO CRD OpenAPI schemas."""
    validators = {}
    for document in documents:
        kind = document["kind"].lower()
        group_version = document["apiVersion"].split("/")
        filename = "-".join([kind, *group_version]) + ".json"
        if len(group_version) == 2:
            filename = f"{kind}-{group_version[0].split('.')[0]}-{group_version[1]}.json"
        if filename not in validators:
            if document["apiVersion"] == "external-secrets.io/v1":
                crd_kind = {"externalsecret": "externalsecrets", "secretstore": "secretstores"}[
                    kind
                ]
                crd = yaml.safe_load((schema_dir / f"{crd_kind}.yaml").read_text(encoding="utf-8"))
                versions = {
                    item["name"]: item for item in crd["spec"]["versions"] if item["served"]
                }
                schema = versions["v1"]["schema"]["openAPIV3Schema"]
            else:
                schema = json.loads((schema_dir / filename).read_text(encoding="utf-8"))
            validators[filename] = Draft7Validator(schema)
        error = next(validators[filename].iter_errors(document), None)
        if error is not None:
            path = ".".join(str(part) for part in error.absolute_path) or "<root>"
            identity = f'{document["kind"]}/{document["metadata"]["name"]}'
            raise InvalidProfile(f"schema failed for {identity} at {path} ({error.validator})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--provider", required=True, choices=PROVIDERS)
    parser.add_argument("--schema-dir", required=True, type=Path)
    parser.add_argument("--allow-examples", action="store_true")
    parser.add_argument("--phase", choices=PHASES, help="write just this validated phase to stdout")
    args = parser.parse_args()
    if args.allow_examples and args.phase:
        parser.error("example profiles cannot emit apply-ready phase files")
    try:
        docs = list(yaml.safe_load_all(render(args.profile)))
        validate(docs, args.provider, allow_examples=args.allow_examples)
        schema_check(docs, args.schema_dir)
    except (OSError, KeyError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        print(f"validation failed: {error}", file=sys.stderr)
        return 1
    if args.phase:
        yaml.safe_dump_all(phase_resources(docs, args.phase), sys.stdout, sort_keys=False)
    else:
        print(f"{args.provider}: {len(docs)} resources passed schema and deployment policy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
