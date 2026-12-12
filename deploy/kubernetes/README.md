# Managed Kubernetes deployment profiles

Use the [v1 EKS, AKS and GKE overlays](v1/overlays/) to deploy the existing Lumen images with private, external data services. [ADR-0034](../../docs/architecture/0034-portable-managed-kubernetes.md) records the deployment decisions. Local development continues to use Compose.

The profiles contain reserved example DNS names, IPs, identity values and image names. Copy the deployment tree as a release configuration, replace its placeholders and pin the backend and frontend to digests built from the same commit. Keep .env files and developer settings out of the build context. Build the backend from `backend/Dockerfile` with context `backend/`. Build `frontend/Dockerfile.fast` with the repository root as context and production defaults for the same-origin API and WebSocket URLs. Keep the Kubernetes release script and Nginx config in the copied tree.

## Platform prerequisites

Use a private, multi-zone cluster and private DNS, registry, data services and vault access. Kubernetes NetworkPolicy enforcement, a functioning Metrics API and the matching cloud load balancer controller are prerequisites. Set the CNI DNS rule to the cluster's actual CoreDNS or node-local DNS endpoints. Replace the reserved CIDRs with the narrow RFC 1918 client and service ranges for that environment. Keep DNS answers for the private service names within those ranges. Verify enforced policy with the actual CNI and load balancer dataplane. AKS and GKE use local node backends and health checks. Keep node ports private and limit their ingress with provider firewalls. EKS requires the AWS Load Balancer Controller and uses internal NLB IP targets with client IP preservation. Provision the DNS record and cert for the frontend's private endpoint. [Kubernetes Service documentation](https://kubernetes.io/docs/concepts/services-networking/service/), [EKS NLB controller](https://kubernetes-sigs.github.io/aws-load-balancer-controller/latest/guide/service/nlb/), [AKS internal load balancer](https://learn.microsoft.com/azure/aks/internal-lb), [GKE internal load balancer](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/service-load-balancer).

Install the External Secrets Operator and its `external-secrets.io/v1` CRDs under a platform-managed identity. Limit the provider role to reading the three configured vault entries and any required scoped decrypt permission. Scope federation to the cluster issuer and `system:serviceaccount:lumen:lumen-secret-reader`. The controller needs TokenRequest permission for the reader, and Lumen workload pods use a separate service account with no credential mount. The EO controller and vault use the platform's private network path.

| Profile | Secret store identity | Enable and configure |
| --- | --- | --- |
| EKS | IAM Roles for Service Accounts | Associate the cluster OIDC provider. Set the role ARN, AWS region and allowed Secrets Manager resource ARNs. [ESO AWS provider](https://external-secrets.io/latest/provider/aws-secrets-manager/) |
| AKS | Microsoft Entra Workload ID | Enable workload identity and OIDC. Set the client and tenant IDs, federated credential and Key Vault URI. Give only secret-read permissions on the required objects. [ESO Azure provider](https://external-secrets.io/latest/provider/azure-key-vault/) |
| GKE | Workload Identity Federation for GKE | Configure the cluster workload pool and linked Google service account. Set the project, cluster location/name and private Secret Manager access. Scope the secret accessor role to the three entries. [ESO Google provider](https://external-secrets.io/latest/provider/google-secrets-manager/) |

Each vault entry contains a JSON object. The keys of the runtime object must match the required references in [deployments.yaml](v1/base/deployments.yaml). Keep the database role for ordinary queries and writes separate from the migrator, with RLS and least-privilege grants intact. The migration entry contains `MIGRATION_DATABASE_URL` only. The TLS entry contains `tls.crt` (PEM certificate and intermediates) and `tls.key` (PEM private key). Environment-based credentials take effect with new pods. Rotate with overlapping valid credentials and a controlled rollout. Roll the frontend after cert refresh because Nginx loads it at startup. Preserve keys needed to decrypt vault data and validate existing sessions when planning rotations and restores.

## External service contracts

| Service | Required behavior and compatibility |
| --- | --- |
| PostgreSQL | PostgreSQL 16 and pgvector, private TCP and DNS, trusted TLS, migrations and an advisory lock on a pinned session. Use `postgresql+asyncpg://.../database?ssl=verify-full` for the API and migration connections. Keep the Alembic version readable by the runtime role. Use session-compatible endpoints that preserve app transaction and RLS semantics. Qualify a pooler before adding it. Keep versioned backups and a separate restore target. |
| Redis | A private non-sharded Redis-compatible service for the existing broker, results, replay/cache, locks and RedBeat. Set `REDIS_URL`, `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND` explicitly. Use `rediss://.../db?ssl_cert_reqs=required&ssl_check_hostname=true` and verify each client against the chosen service. Keep scheduled entries and lock data on persistent, non-evicting capacity. Confirm the provider's supported logical DBs, eviction and failover behavior before selecting endpoints. |
| OpenSearch | Private TLS OpenSearch compatible with the existing versioned index, hybrid normalization pipeline, kNN and active embedding fingerprint. Supply Basic auth scoped to the required index and pipeline operations. AWS managed OpenSearch settings that require SigV4-only authentication and managed search engines without the needed API are incompatible with the existing adapter. |
| S3-compatible object store | Supply the private service endpoint, signing region, precreated private bucket and the exact HTTPS endpoint browsers can reach for presigned requests. URLs must retain their signed host and headers. Require SigV4 credentials, direct multipart create/upload/complete/abort and signed range reads. The bucket policy must grant scoped object and multipart operations, deny public access and omit bucket creation permission. Preconfigure the exact Lumen web origin for CORS and lifecycle cleanup for abandoned multipart uploads. Native Azure Blob/GCS protocols, native workload identity credentials and IAM credentials requiring an STS session token are unsupported by the current explicit key-pair adapter. Qualify an S3-compatible service that provides these operations and credentials. |

Set `S3_CORS_ALLOWED_ORIGINS` and both browser-facing OAuth URLs to the deployment origin and its intended return path. Qualify the allowlisted egress proxy policy for reachable model and Google Drive endpoints and block arbitrary internet destinations. The example allows the configured proxy and fixed service networks for API and workers. RedBeat uses DNS, PostgreSQL and Redis. Keep the first two backend egress rules aligned with the scheduler rules and use the same PostgreSQL address and port for the migration policy. The profile starts with sandbox execution, web search and telemetry export disabled. Exporting telemetry or supporting a sandbox runner requires qualified sinks or runtime isolation and corresponding egress rules. Use trusted service certificates discoverable by all four clients. Verify any extra CA distribution in that environment before rollout.

## Offline verification

Use `kubectl kustomize` with local resources only. The schema gate consumes Kubernetes v1.34.1 standalone strict schemas and the two ESO v1.0.0 CRD YAMLs. Cache these one time and carry the cache into your offline environment. If you deploy against another served API version, validate its corresponding schemas and controller compatibility as well.

Run the following cache preparation and local checks from the repository root. The web fetches only populate the schema cache.

```powershell
$lumenSchemaCache = Join-Path $env:TEMP "lumen-kubernetes-v1.34.1-schemas"
New-Item -ItemType Directory -Force $lumenSchemaCache | Out-Null
$lumenNativeSchemas = @("configmap-v1", "deployment-apps-v1",
  "horizontalpodautoscaler-autoscaling-v2", "job-batch-v1", "namespace-v1",
  "networkpolicy-networking-v1", "poddisruptionbudget-policy-v1", "service-v1", "serviceaccount-v1")
foreach ($lumenSchema in $lumenNativeSchemas) {
  $lumenUri = "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/v1.34.1-standalone-strict/$lumenSchema.json"
  Invoke-WebRequest $lumenUri -OutFile (Join-Path $lumenSchemaCache "$lumenSchema.json")
}
foreach ($lumenSchema in @("externalsecrets", "secretstores")) {
  $lumenUri = "https://raw.githubusercontent.com/external-secrets/external-secrets/v1.0.0/config/crds/bases/external-secrets.io_$lumenSchema.yaml"
  Invoke-WebRequest $lumenUri -OutFile (Join-Path $lumenSchemaCache "$lumenSchema.yaml")
}
uv sync --locked --extra dev --project backend
```

Disconnect from the network and run these commands from the repository root. The locked backend environment supplies Python, PyYAML, jsonschema and pytest.

```powershell
foreach ($lumenCloud in @("eks", "aks", "gke")) {
  backend/.venv/Scripts/python.exe -m deploy.kubernetes.validate "deploy/kubernetes/v1/overlays/$lumenCloud" --provider $lumenCloud --schema-dir $lumenSchemaCache --allow-examples
  if ($LASTEXITCODE -ne 0) { throw "$lumenCloud validation failed" }
}
backend/.venv/Scripts/python.exe -m pytest deploy/kubernetes/tests -q
```

## Release, drain and rollback

1. Select the intended context and Region, and serialize the release in the deployment controller. Start with a reviewed release commit and known-good data snapshots. Give the migration Job a distinct DNS-safe name beginning with `lumen-migrate-` for each release attempt.
2. Validate the edited overlay without `--allow-examples`. Repeat with `--phase foundation`, `--phase migrate` and `--phase runtime` to produce separate YAML files. Validate schema and policy before applying any phase. Use a trusted output directory for the manifests. The CLI refuses to emit phase files for the stock placeholders.
3. Apply foundation resources. Wait for all three ExternalSecrets to report `Ready=True`. Check the app pod identities, private routes and trusted certificates. Review a blue/green or maintenance window for a schema change that can break the prior runtime.
4. Apply the single migration Job and wait for `Complete=True`. It locks PostgreSQL while upgrading and compares the resulting revision to the image head. Halt on failure and diagnose using sanitized Job logs and database events. Keep failed Job evidence before launching a fresh one. Never run two separate releases against the same database.
5. Apply runtime resources and wait for rollout of all five Deployments. The API, scheduler and worker init containers reject the wrong schema revision and empty or insecure service credentials before starting any serving process. API readiness includes the external dependency checks. Worker and scheduler readiness check the broker transport and process. Use queue age, task progress and scheduler dispatch signals to confirm actual work. With an autoscaler active, let it own live replica counts between releases. Apply the intended replica defaults with field ownership that permits scaling.
6. Record the release digest, migration revision, data endpoint qualification, placement, readiness and rollback checkpoint. Read back a private synthetic upload, a cited streamed answer and a scheduled run. Rehearse fresh login and cross-tenant denial. Tear down synthetic data and users through the application, including unfinished multipart sessions. Confirm the expected audit trail.

Frontend and API receive a short drain delay for endpoint changes, then start bounded shutdown. API streams can end during a rollout or node loss. Verify reconnect and replay behavior for the actual load balancer's idle timeout. General workers have a 10-minute warm shutdown allowance and the media pool has 30 minutes. Choose node maintenance limits and a scale-down policy that allow those windows. A hard node failure can redeliver or interrupt work according to the existing task semantics. Verify cleanup and idempotency. RedBeat runs one replica with `Recreate` plus its Redis leader lock. Expect a brief scheduling pause during handoff. Avoid force-deleting a scheduler on an unreachable node and verify that failover produced one dispatch per due schedule.

Rollback to recorded image digests only if their expected revision matches the current database. For a schema-incompatible change, prefer a compatible forward migration or restore to a new isolated target. Rehearse restoring PostgreSQL, its extension and grants, object versions, secret references and vault encryption keys, and a matching OpenSearch snapshot or rebuilt index. Reconcile pending jobs, RedBeat schedules and outbox state before re-enabling consumers. Never restore ephemeral Redis state over active consumers. Validate data and tenant integrity on the restore target before any traffic cutover.

## Capacity and regional rehearsal

The CPU HPA ceilings are four frontend, four API, four general-worker and three media pods. The starting database pool is bounded by the current SQLAlchemy default of 5 connections and 10 overflow per process plus an audit pool of 2. Count API, both worker parents and children, one scheduler and one extra surge pod for each autoscaled backend Deployment. This rollout estimate covers 29 backend processes, or 493 connections, plus two simultaneous migration sessions. Terminating pods can remain alive beyond the surge count and retain their pools during drain, particularly in the media pool. Reserve headroom for that overlap, operators, failover and maintenance. Measure actual connections under concurrent rollout and scale-down and choose lower HPA ceilings or a qualified pooler if your database budget is smaller. For media nodes reserve ephemeral storage, CPU and memory for the input and generated temporary working files. Check limits with maximum-sized synthetic assets. [HPA behavior](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/), [pod termination](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/#pod-termination).

For each profile and intended Region, repeat the following in a disposable private environment with synthetic data. Record Region/zones, managed service SKUs, image and fixture digests, client count, operation timeout, concurrency and test duration for each run.

1. Check cluster, vault, database, Redis, OpenSearch and S3-compatible feature availability, private endpoint connectivity and zone placement. Confirm load balancer health and direct object-store CORS and Range behavior from a real browser. Verify that external clients cannot reach health, metrics, internal endpoints or the API Service directly.
2. Create two tenant fixtures. Upload a small document and a large synthetic media object, observe ingestion, check denied access from the second tenant and stream a cited answer in the authorized tenant. Cancel an active turn and check the resulting terminal event. Collect API and audit evidence without payload credentials.
3. Ramp chat and ingestion concurrency over three fixed steps. Keep the same dataset and test durations for each profile. Record time to first token, complete-turn and ingestion p50/p95/p99, error/timeout/cancellation rates, retrieval quality, queue lag, DB connections, pod restarts, scaling and provider throttling. Estimate costs from actual provider usage telemetry and cloud billing output if available.
4. At one fixed load tier, repeat with one API pod rollout, one node drain, a worker termination and a controlled dependency outage in the isolated environment. Record downtime, replay, warm completion, task and scheduler duplication, restore time and data loss. Exercise a bad runtime secret, blocked data endpoint and mismatched migration revision. Check workloads fail closed and the second scheduler remains blocked.
5. Restore from the captured checkpoint, run the same read-back and denial suite, remove synthetic objects, users and abandoned upload parts, then tear down the disposable environment.

Example manifests passed offline render, schema and policy checks. Actual regional availability, release compatibility with managed services, throughput, recovery time and cost are unknown until the corresponding rehearsals run.

## Hardened Kubernetes Sandbox Overlay

For isolated code-execution workloads without a single-host Docker socket ([ADR-0038](../../docs/architecture/0038-kubernetes-sandbox-and-binary-staging.md), Issue #1066), see [v1/overlays/sandbox-hardened/](v1/overlays/sandbox-hardened/README.md). It provisions the restricted `lumen-sandboxes` namespace, `gvisor` and `kata` `RuntimeClass` definitions, default-deny egress/ingress `NetworkPolicy`, least-privilege namespace `Role`/`RoleBinding`, and `ResourceQuota`/`LimitRange`. GKE Standard with GKE Sandbox (`RuntimeClass: gvisor`) is the initial target and defaults to `replicas: 0` until operator canary checks pass; AKS (`kata-vm-isolation`) and EKS remain unverified follow-ups.
