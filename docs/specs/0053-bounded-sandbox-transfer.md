# Spec 0053 — Bounded sandbox transfer and isolated provisioning

[Issue #1060](https://github.com/k-sandhu/lumen-copilot/issues/1060) implements
the Docker controls and private transfer seam in
[ADR-0038](../architecture/0038-kubernetes-sandbox-and-binary-staging.md).
Keep the existing public API, execution authorization, tenant accounting,
artifact publication, and the default interactive deployment profile.

## Interpreter and workspace

Use interpreter isolated mode for every runner-initiated Python process
inside a sandbox. Install admitted wheels with `python3 -I -m pip --isolated`
from a trusted working directory using the offline wheelhouse. Keep site
initialization disabled for housekeeping. Add approved package and workspace
import paths only in the explicit model-code launcher after isolated startup.
Preserve writable interactive scratch and safe imports from admitted packages.
Package acquisition precedes staging. [Python isolated mode](https://docs.python.org/3.12/using/cmdline.html#cmdoption-I) and [pip options](https://pip.pypa.io/en/stable/cli/pip/).

The analytical execution option is explicit and requires an enrolled hardened
Docker profile. Use a fresh non-root workload and a bounded named input volume
for that execution. A trusted, offline staging container receives verified bytes
through the Docker archive transport. Attach the volume read-only at
`/workspace/inputs` and verify the actual mount and UID before handing over code.
Keep writable workspace and output files outside the input mount. Once the fresh
workload holds the volume, remove the staging container. Confirm both containers
and the volume have been removed before releasing captured output. Never give
either container application credentials, object keys or transfer URLs. Existing
interactive environments retain their working semantics. [Docker read-only volumes](https://docs.docker.com/engine/storage/volumes/#use-a-read-only-volume).

Only trusted application code supplies an opaque object and immutable revision,
authorized byte source, length, hash, normalized destination and flattened
lineage roots. The existing authorization boundary requires revalidation of
retained roots before subsequent interactive reuse. Store the admitted union
by tenant, owner and exact active session generation. Existing generations
with unknown provenance cannot adopt staged roots. Until the governed resolver
and artifact lineage checks in #1068 are enrolled, the application refuses
staged inputs and closes generations already carrying staged roots. Generic
input lookup and the analytical package image have separate tracked work.

## Private transfer protocol

Use the token-gated runner endpoint for framed binary requests and responses.
Start with the big-endian length of a bounded UTF-8 JSON header. The header binds
the transfer to the execution and generation and lists validated file metadata
including each length and SHA-256. Follow with those files' binary bytes in
manifest order. Use a maximum of 64 files, a 1 MiB metadata limit, and a 32 MiB
aggregate ingress limit. The configured output budget can only narrow the runner
ceiling. Cap the concurrent transfer slots before reading input, and enforce the
deadline through admission, staging and execution. Bound the actual response
writes by ten seconds and the execution deadline plus a five-second transfer
grace, whichever comes first. A stalled recipient releases the spool and
permit. Stop fences only the addressed generation, and a blocked Docker
call in one sandbox cannot hold the lifecycle lock of another. Track each
analytical resource name before creation. Stop reports pending while a create
is in flight or its outcome remains unconfirmed. A lost reply requires positive
reconciliation of the exact resource from the enrolled daemon. Authenticate
before reading the body. Reject oversize manifests or payloads, incomplete and
extra bytes, length/hash mismatches, duplicate destinations, and stale
generations before model dispatch. Always close temporary files on error or
disconnect.

Spool validated bytes in the private worker and runner paths with bounded
chunk buffers. Count all Docker archive entries, including directories,
under a separate 256-entry metadata limit. Stream validated members into the
runner's spool and transfer file-backed outputs to the worker. Publish only verified files through the
existing artifact service using the same transaction and cleanup semantics as
[spec 0048](0048-sandbox-output-and-tool-accounting.md). Keep partial capture
truthful and withhold corrupt or incomplete files. The previous JSON transport
can serve explicitly compatible, small requests with an ingress and egress cap.
Analytical execution requires the binary protocol and never downgrades.

## Verification

Exercise the actual Python command and an approved offline package across turns
in an isolated Docker environment. Confirm non-root ownership, denied writes
and permission changes, no network, exact staged bytes, and teardown of the
workload and input volume. Round trip a representative synthetic 25–32 MiB file,
observe worker and runner memory, and cover interruption, oversize, truncation,
invalid hash and unauthorized references. Report Docker evidence separately
from an enrolled hardened host verdict.


### Local evidence

A disposable Docker fixture routed a 31,438,848-byte CSV through the worker,
the authenticated runner, Docker ingress and archive collection, and verified
the checksum on the returned spool. It rejected a 34 MiB output under the 32 MiB
cap and removed the session. After the lifecycle fixes, the worker allocation
peak was 963,037 bytes by `tracemalloc`. The runner peak working set grew
from 59.32 to 62.22 MiB. The pinned S3 client uploaded the same size through file-backed
`put_object` to isolated MinIO, where a checksum-verified download and deletion
read-back passed. Python allocation peak for that upload was 2,157,093 bytes.
These measurements cover the test processes and fixture size. The staged input
and Docker workspace still consume their separately bounded storage.

A disposable Linux Docker `runc` fixture verified UID 1000, a read-only input
mount by `statvfs`, exact bytes, denied write and chmod, and cleanup. The hardened
deployment requires an enrolled `runsc` daemon and pinned image. This local
Docker check did not run on an enrolled daemon.

The PostgreSQL 16 fixture used exact committed copies of migration prerequisites
`0062_query_governor` and `0063_database_catalog`. It checked a single Alembic
head, preserved a legacy workspace, confirmed the nullable JSONB field, rejected
lineage writes to that untracked generation, and exercised owner, tenant, and
generation isolation after replacement. Downgrade and re-upgrade retained the
session. The temporary database was removed.
