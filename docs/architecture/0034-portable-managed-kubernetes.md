# 34. Portable deployment on managed Kubernetes

**Status** Accepted direction, deployment verification pending.

**Tracking** [#997](https://github.com/k-sandhu/lumen-copilot/issues/997).

**Related:** [ADR-0005](0005-local-run-and-developer-workflow.md), [ADR-0010](0010-dedicated-text-search-engine.md), [ADR-0015](0015-scheduling-and-headless-runs.md).

## Decision

Ship a versioned Kustomize base for the existing API, compiled frontend, general Celery pool, bounded media pool, RedBeat scheduler and a one-shot migration Job. Supply EKS, AKS and GKE overlays. The same application images and HTTP and WebSocket interfaces serve each profile. Compose remains the local workflow.

Expose a private TLS load balancer only for the static frontend and its same-origin edge proxy. Forward versioned API traffic and chat WebSockets to a ClusterIP service. Keep health, documentation, schema, metrics and internal endpoints outside public routing. Keep API and scheduler workloads private. Default-deny pod networking and add only the application flows and the cluster-specific DNS and private service destinations required for release.

A namespaced External Secrets Operator store uses a referenced service account with AWS IRSA, Azure Workload Identity or GKE Workload Identity. Limit the vault role to the three referenced sources for runtime configuration, migration authentication and the frontend certificate. Lumen pods do not inherit that reader identity. Required Kubernetes Secret keys and TLS files must materialize before their consumers start. No development settings or data-service fallback.

Run migrations as a separate release phase using a DB role permitted to migrate the schema. Serialize release changes, take a PostgreSQL advisory lock for migration, and wait for Job completion before applying the runtime phase. Each API, scheduler and worker startup checks that the database revision matches its image. Skip the Compose container entrypoint so pod startup never performs DDL.

Keep RedBeat at one replica with `Recreate`, the existing Redis leader lock and egress limited to DNS, PostgreSQL and Redis. Split worker queues so media cannot starve general work. Give the frontend, API and both worker pools independent bounded CPU autoscaling, disruption budgets and resource requests. Account for PostgreSQL connections per process and pool child, including audit connections, deployment surge, overlapping terminating pods and migration sessions. Treat CPU scaling as a starting profile and validate connection, queue and provider limits before raising it.

Use a short endpoint-removal delay and bounded application shutdown for frontend and API. Retain Redis-backed replay and the existing terminal semantics. A pod lost during a turn can require reconnect or retry. Workers receive a warm shutdown window, while recovery of an interrupted task follows the existing acknowledgement and idempotency rules.

## Data contracts and verification

Require private PostgreSQL with pgvector and the current migrations, non-sharded Redis-compatible endpoints for cache, broker, results and RedBeat, and TLS OpenSearch with hybrid search, kNN and the current embedding fingerprint. Require S3-compatible storage for browser multipart uploads and signed range reads. The private service endpoint and browser endpoint may differ, but signing must use the browser-visible host. Preconfigure exact-origin CORS and an incomplete multipart lifecycle on that bucket.

The S3 gateway currently requires explicit access and secret keys. Its default credential chain cannot consume pod identity, and the templates do not substitute Azure Blob, GCS or an IAM-only OpenSearch API for an adapter with different authentication and protocol requirements. Federated identity covers credential delivery. The Compose sandbox runner requires a container-engine integration outside these profiles.

[ADR-0038](0038-kubernetes-sandbox-and-binary-staging.md) defines the Kubernetes
sandbox boundary and provider enrollment requirements. Adoption of a managed
deployment profile alone leaves code execution disabled.

Render all profiles offline and validate schema and policy. Verify the release workflow rejects provider mismatches, permissive edge exposure, optional secrets or a second scheduler. Rehearse read-back, restoration, draining and load in an isolated regional cluster before rollout. Live throughput, regional availability and cost remain unverified.
