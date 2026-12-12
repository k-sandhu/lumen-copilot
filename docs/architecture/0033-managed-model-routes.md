# 33. Regional managed model routes

- **Status:** Accepted for implementation under the December 11 product decision
- **Tracking:** [#998](https://github.com/k-sandhu/lumen-copilot/issues/998)
- **Extends:** [ADR-0003](0003-application-stack.md), [ADR-0004](0004-architecture-boundaries-and-adapters.md), [ADR-0031](0031-provider-billed-cost.md)

An operator can register explicit Amazon Bedrock, Azure OpenAI and Vertex AI
routes in the existing model gateway. The deployment cloud does not choose
the model provider. Use a stable operator route ID prefixed with
`managed-bedrock/`, `managed-azure/`, or `managed-vertex-ai/` in the existing model registry and an independent, explicitly versioned provider model or named
deployment. Existing model IDs and the default configuration remain valid.

## Route and identity matrix

| Provider | LiteLLM 1.55.9 transport | Refreshable workload identity | Regional route |
| --- | --- | --- | --- |
| Bedrock | Converse for chat. Native Bedrock embedding for vectors. | AWS workload credential chain restricted to web identity, container role, or instance role. | Explicit commercial region and in-region foundation model. Cross-region model profiles are excluded. |
| Azure OpenAI | Native Azure OpenAI with explicit API version. | Entra workload identity with explicit application ID, directory ID and mounted federated token. | Explicit resource and deployment. Require an operator-verified regional deployment. |
| Vertex AI | Native regional Vertex Gemini and embedding adapters. | Explicit mounted Google external-account OIDC credential configuration. | Explicit project and region. Global is excluded. |

Official references for the provider wire and workload setup are
[AWS Converse and streaming tool support](https://docs.aws.amazon.com/bedrock/latest/userguide/tool-use-client-side.html),
[AWS credentials](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html),
[AWS endpoint resolution](https://docs.aws.amazon.com/sdkref/latest/guide/feature-ss-endpoints.html),
[Azure deployment names](https://learn.microsoft.com/en-us/azure/developer/ai/how-to/switching-endpoints),
[Azure workload authentication](https://learn.microsoft.com/en-us/python/api/azure-identity/azure.identity.aio.workloadidentitycredential),
[Vertex model locations](https://docs.cloud.google.com/gemini/platform/resources/locations),
[Vertex function calling](https://docs.cloud.google.com/gemini/platform/models/tools/function-calling),
[Vertex text embeddings](https://docs.cloud.google.com/gemini-enterprise-agent-platform/reference/models/text-embeddings-api),
and [Google workload identity federation](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-other-providers).

Regions and operations are an operator allow-list, checked before any model
dispatch. A tool-bearing request needs an explicit tool capability. Historical
tool results count as tool-bearing. Toolkit support in one mode does not prove
support in another. Missing or mismatched credentials, unsupported operations,
and disallowed regions stop at that route. Use the provider's published regional
endpoint and deployment policy. The Azure resource hostname alone cannot attest
deployment type or processing geography. The operator must verify regional SKU
and policies as part of setup. Runtime configuration is not a health check.

No caller (including a tenant-provider route) can supply alternate credentials,
project, deployment, or base URL for an operator-managed route. Credential and
token values stay in the provider boundary. Existing usage and spend accounting
records observed token counts and bills only if the provider reports an
authoritative cost. Track first-token and completion latency under the stable
route ID. SDK fixtures exercise streaming, tools, cancellation, timeouts and
credential rejection without using cloud accounts.

## Configuration and deployment

Supply `LLM_MANAGED_MODELS` as a JSON list of routes and
`LLM_MANAGED_REGIONS` as a JSON mapping of provider to allowed regions. Add
the selected route ID to the existing `CHAT_MODEL_REGISTRY` to make it
selectable in chat. To use it for default gateway calls, explicitly select it
in `LLM_MODEL`. A route declaration alone does not select it.

An illustrative route and allow-list are:

```json
{
  "id": "managed-azure/work",
  "provider": "azure",
  "region": "eastus2",
  "deployment": "lumen-regional-chat",
  "azure_resource": "lumen-regional-example",
  "azure_api_version": "2024-10-21",
  "capabilities": ["chat", "stream", "tools"]
}
```

```json
{"azure": ["eastus2"]}
```

- AWS requires `LLM_MANAGED_AWS_IDENTITY` set to `web_identity`, `container`,
  or `instance`. Configure just that AWS workload credential source.
- Azure requires `LLM_MANAGED_AZURE_TENANT_ID`, `LLM_MANAGED_AZURE_CLIENT_ID`,
  and an absolute `LLM_MANAGED_AZURE_TOKEN_FILE` pointing to the mounted
  federated token. Use the regional deployment and named resource in the route.
- Vertex requires `vertex_project` in its route and an absolute
  `LLM_MANAGED_VERTEX_CREDENTIAL_FILE` containing the Google external-account
  configuration for a mounted OIDC subject token. The application accepts
  Google's STS endpoint and optional Google service-account impersonation
  endpoint. User ADC and service-account key JSON are excluded.

For Vertex AI, the gateway scopes the Google token exchange to
cloud-platform and refreshes the mounted subject through Google Auth. It
supplies the access token to a request-local instance of LiteLLM's Vertex
adapter with the selected project and region. This isolates a managed
request from the installed SDK's process-global legacy Vertex credentials.

Managed Azure requests use a resource-bound OpenAI SDK client over the
gateway pool, with redirects and SDK retries disabled. A competing SDK key
or inherited authentication headers reject the managed route. Bedrock's
workload STS client uses AWS regional endpoints and ignores endpoint URL
overrides from the environment and shared profile. Vertex identity
exchanges reject redirects and endpoints outside the validated STS or
impersonation locations.
Managed adapters use the gateway's audit, usage and latency
reporting and suppress the SDK's raw request and response callbacks.
Managed transport rejects enabled SDK verbose output.

The adapter uses the locked `aiobotocore`, `azure-identity`, and `google-auth`
libraries for credential handling. Cloud authorities, service identities and
role grants are deployment inputs. Fixture tests supply fake credentials and
capture provider routing in the installed LiteLLM SDK.

## Embedding compatibility and reindex

Managed embedding candidates specify output width and a model-space revision.
Width equality is insufficient. The coordinate-space identity also binds the
provider, deployment, region, and applicable project/resource and protocol.
The old identity remains byte-for-byte unchanged while using the existing
embedding route. Selecting a managed embedding candidate cannot activate it
through an ordinary gateway call. Reindex and independently verify a separate
index before binding the new vector space to production. The gateway accepts proof from an injected verifier for that exact fingerprint. No application path supplies the verifier in this change.

The separately tracked cutover verifies the target schema/provider dimensions,
embeds the corpus into an isolated index and checks counts, ACL parity, citation
read-back, exact fingerprint, readiness and rollback before enabling the route.
[Titan Text Embeddings V2](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-titan-embed-text.html) produces at most 1024 dimensions.
Using it requires a separate index and ingestion width under #1007.
For Vertex, set the ingestion batch size to the selected model's documented
request limit. A gemini-embedding-001 cutover uses
`INGESTION_EMBED_BATCH_SIZE=1`.
Keep the old index searchable until cutover has passed. Route and width fixtures
in this issue provide conformance evidence. They provide no live readiness,
quality or cost evidence.
