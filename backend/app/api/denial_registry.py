"""Registered ownership of authenticated direct-resource denial guards (#579).

The manifest is intentionally API-facing: it names the actual method/template,
the service that owns INV-1/INV-2 non-disclosure, and the stable attempted action.
Tests reconcile it with FastAPI's live route registry so any new authenticated
target-bearing route cannot silently omit the canonical recorder.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DenialGuardRoute:
    method: str
    path: str
    owner: str
    attempted_action: str
    role_owner: str | None = None


# These non-path-target operations have confirmed denial ownership: upload
# checks a body-selected collection, chat/schedule creation select an assistant,
# database chat selects a view or evidence cell in the body, managed-source
# creation has a service-local role guard, and integration recommendations
# check body-selected in-scope sources. Other list/create routes are absent.
EXPLICIT_GUARDED_NON_TARGET_ROUTES = frozenset(
    {
        ("POST", "/api/v2/document-uploads"),
        ("POST", "/api/v1/sources"),
        ("POST", "/api/v1/answers/structured"),
        ("POST", "/api/v1/chat/sessions"),
        ("POST", "/api/v1/database/chat/plan"),
        ("POST", "/api/v1/database/chat/run"),
        ("POST", "/api/v1/database/chat/cell"),
        ("POST", "/api/v1/schedules"),
        ("POST", "/api/v1/web-imports/commit"),
        ("POST", "/api/v1/recommendations/integrations"),
    }
)


# Retired endpoints authenticate, then unconditionally return 410 without a
# resource lookup. They are classified, but have no terminal 403/404 to audit.
RETIRED_RESOURCE_ROUTES = {
    ("POST", "/api/v1/documents"): "document_upload_retired",
    ("GET", "/api/v1/documents/{document_id}/content"): "document_content_retired",
}

# Non-route target seams added by the media lifecycle also use the same helper.
DIRECT_RESOURCE_SERVICE_GUARDS = (
    ("DocumentUploadService", "expire_if_needed", "document_upload.expire"),
    ("DocumentUploadService", "recover_completing", "document_upload.recover"),
)

# These new system/control seams have no authenticated resource 403/404. Their
# typed outcomes retain main's ownership rather than inventing user attribution.
NON_RESOURCE_DENIAL_SEAMS = {
    "POST /api/v1/retrieval/passages": (
        "RetrievalService intersects body scopes with current ACLs and returns indistinguishable "
        "empty results for inaccessible targets; PassageRetrievalService owns retrieval.query"
    ),
    "DocumentUploadService.audit_rejection": (
        "non-permission lifecycle error sink; no resource lookup or terminal denial"
    ),
    "app.ingestion.reembed._main": "system inventory/reservation CLI; no user authorization guard",
    "app.tasks.upload_janitor.sweep_expired_uploads_async": (
        "system discovery skips vanished candidates; recovery uses DocumentUploadService"
    ),
    "app.services.tools.gate.PolicyApprovalGate": (
        "INV-7 admission returns a recorded approval/refusal, not a resource 403/404"
    ),
    "app.services.tools.runner.ToolRunner": (
        "tool refusals use tool.invoked/tool.result; T2 intent/results retain durable AuditSink"
    ),
    "app.services.transcript_recall.SessionTranscriptReader.recall": (
        "internal runtime-bound current-session read; the model cannot choose session/message ids; "
        "missing/wrong-owner bindings return no turns and log miswiring, not a resource 403/404; "
        "the tool invocation/result retain ToolRunner audit ownership"
    ),
}


DIRECT_RESOURCE_DENIAL_GUARDS = (
    DenialGuardRoute(
        "POST", "/api/v1/answers/structured", "StructuredAnswerService", "answer.structured"
    ),
    DenialGuardRoute(
        "WEBSOCKET", "/ws/chat/{stream_id}", "ChatStreamAccessService", "chat.stream.subscribe"
    ),
    DenialGuardRoute(
        "POST", "/api/v1/database/chat/plan", "AgentGovernedSql", "database.chat.plan"
    ),
    DenialGuardRoute("POST", "/api/v1/database/chat/run", "AgentGovernedSql", "database.chat.run"),
    DenialGuardRoute(
        "POST", "/api/v1/database/chat/cell", "AgentGovernedSql", "database.chat.cell"
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/assistants/{assistant_id}/certify",
        "AssistantGovernanceService",
        "assistant.certify",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/assistants/{assistant_id}/feature",
        "AssistantGovernanceService",
        "assistant.feature",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/assistants/{assistant_id}/disable",
        "AssistantGovernanceService",
        "assistant.disable",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/assistants/{assistant_id}/transfer-ownership",
        "AssistantGovernanceService",
        "assistant.transfer_ownership",
        "require_roles",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/admin/database-catalog/sources/{source_id}",
        "AdminCatalog",
        "database_catalog.read",
        "require_roles",
    ),
    DenialGuardRoute(
        "PATCH",
        "/api/v1/admin/database-catalog/sources/{source_id}",
        "AdminCatalog",
        "database_catalog.update",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/database-catalog/sources/{source_id}/validate",
        "AdminCatalog",
        "database_catalog.validate",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/database-catalog/sources/{source_id}/disable",
        "AdminCatalog",
        "database_catalog.disable",
        "require_roles",
    ),
    DenialGuardRoute(
        "PUT",
        "/api/v1/admin/database-catalog/sources/{source_id}/views/{view_alias}",
        "AdminCatalog",
        "database_catalog.curate",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/database-catalog/sources/{source_id}/views/{view_alias}/examples/verify",
        "AdminCatalog",
        "database_catalog.verify_example",
        "require_roles",
    ),
    DenialGuardRoute(
        "GET", "/api/v1/assistants/{assistant_id}", "AssistantsService", "assistant.read"
    ),
    DenialGuardRoute(
        "PATCH", "/api/v1/assistants/{assistant_id}", "AssistantsService", "assistant.update"
    ),
    DenialGuardRoute(
        "DELETE", "/api/v1/assistants/{assistant_id}", "AssistantsService", "assistant.delete"
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/assistants/{assistant_id}/publish",
        "AssistantsService",
        "assistant.publish",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/assistants/{assistant_id}/versions",
        "AssistantsService",
        "assistant.versions.read",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/assistants/{assistant_id}/rollback",
        "AssistantsService",
        "assistant.rollback",
    ),
    DenialGuardRoute(
        "POST", "/api/v1/assistants/{assistant_id}/test", "AssistantTestService", "assistant.test"
    ),
    DenialGuardRoute("POST", "/api/v1/chat/sessions", "ChatService", "chat.session.create"),
    DenialGuardRoute(
        "POST",
        "/api/v1/chat/sessions/{session_id}/messages/{message_id}/fork",
        "ChatService",
        "chat.session.fork",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/chat/streams/{stream_id}/cancel",
        "StreamCancellationService",
        "chat.stream.cancel",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/chat/streams/{stream_id}/tool-results/{call_id}",
        "ClientToolCallbackService",
        "chat.stream.client_tool_result",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/chat/streams/{stream_id}/tool-results/{call_id}/output",
        "ClientToolCallbackService",
        "chat.stream.client_tool_output",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/chat/streams/{stream_id}/approvals/{approval_id}",
        "StreamApprovalService",
        "chat.stream.approval.decide",
    ),
    DenialGuardRoute(
        "GET", "/api/v1/chat/sessions/{session_id}", "ChatService", "chat.session.read"
    ),
    DenialGuardRoute(
        "GET", "/api/v1/chat/sessions/{session_id}/usage", "ChatService", "chat.session.usage"
    ),
    DenialGuardRoute(
        "PATCH", "/api/v1/chat/sessions/{session_id}", "ChatService", "chat.session.update"
    ),
    DenialGuardRoute(
        "DELETE", "/api/v1/chat/sessions/{session_id}", "ChatService", "chat.session.delete"
    ),
    DenialGuardRoute(
        "GET", "/api/v1/chat/sessions/{session_id}/messages", "ChatService", "chat.messages.read"
    ),
    DenialGuardRoute(
        "POST", "/api/v1/chat/sessions/{session_id}/messages", "ChatService", "chat.message.send"
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/chat/sessions/{session_id}/sandbox",
        "SandboxSessionService",
        "sandbox_session.read",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/chat/sessions/{session_id}/sandbox/reset",
        "SandboxSessionService",
        "sandbox_session.reset",
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/chat/sessions/{session_id}/sandbox",
        "SandboxSessionService",
        "sandbox_session.close",
    ),
    DenialGuardRoute(
        "GET", "/api/v1/code-runs/{code_run_id}", "SandboxReadService", "code_run.read"
    ),
    DenialGuardRoute(
        "POST", "/api/v1/code-runs/{code_run_id}/cancel", "SandboxSessionService", "code_run.cancel"
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/collections/{collection_id}/ingestion-diagnostics",
        "CollectionsService",
        "collection.ingestion_diagnostics",
        "require_roles",
    ),
    DenialGuardRoute(
        "GET", "/api/v1/collections/{collection_id}", "CollectionsService", "collection.read"
    ),
    DenialGuardRoute(
        "PATCH", "/api/v1/collections/{collection_id}", "CollectionsService", "collection.update"
    ),
    DenialGuardRoute(
        "DELETE", "/api/v1/collections/{collection_id}", "CollectionsService", "collection.delete"
    ),
    DenialGuardRoute("GET", "/api/v1/runs/{run_id}", "RunsReadService", "run.read"),
    DenialGuardRoute("POST", "/api/v1/runs/{run_id}/resume", "RunsControlService", "run.resume"),
    DenialGuardRoute("POST", "/api/v1/runs/{run_id}/cancel", "RunsControlService", "run.cancel"),
    DenialGuardRoute("POST", "/api/v1/runs/{run_id}/reroute", "RunsControlService", "run.reroute"),
    DenialGuardRoute("POST", "/api/v1/schedules", "SchedulesService", "schedule.create"),
    DenialGuardRoute("GET", "/api/v1/schedules/{schedule_id}", "SchedulesService", "schedule.read"),
    DenialGuardRoute(
        "PATCH", "/api/v1/schedules/{schedule_id}", "SchedulesService", "schedule.update"
    ),
    DenialGuardRoute(
        "DELETE", "/api/v1/schedules/{schedule_id}", "SchedulesService", "schedule.delete"
    ),
    DenialGuardRoute(
        "POST", "/api/v1/schedules/{schedule_id}/pause", "SchedulesService", "schedule.pause"
    ),
    DenialGuardRoute(
        "POST", "/api/v1/schedules/{schedule_id}/resume", "SchedulesService", "schedule.resume"
    ),
    DenialGuardRoute(
        "POST", "/api/v1/schedules/{schedule_id}/run-now", "SchedulesService", "schedule.run_now"
    ),
    DenialGuardRoute(
        "POST", "/api/v2/document-uploads", "DocumentUploadService", "document.upload"
    ),
    DenialGuardRoute(
        "GET",
        "/api/v2/document-uploads/{upload_id}",
        "DocumentUploadService",
        "document_upload.read",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v2/document-uploads/{upload_id}/parts",
        "DocumentUploadService",
        "document_upload.sign_parts",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v2/document-uploads/{upload_id}/complete",
        "DocumentUploadService",
        "document_upload.complete",
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v2/document-uploads/{upload_id}",
        "DocumentUploadService",
        "document_upload.abort",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v2/documents/{document_id}/access-url",
        "DocumentAccessService",
        "document.access_url",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v2/documents/{document_id}/transcript",
        "DocumentAccessService",
        "document.transcript.read",
    ),
    DenialGuardRoute("GET", "/api/v1/documents/{document_id}", "DocumentService", "document.read"),
    DenialGuardRoute(
        "GET", "/api/v1/documents/{document_id}/text", "DocumentService", "document.text.read"
    ),
    DenialGuardRoute(
        "DELETE", "/api/v1/documents/{document_id}", "DocumentService", "document.delete"
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/documents/{document_id}/summarize",
        "DocumentSummaryService",
        "document.summarize",
    ),
    DenialGuardRoute(
        "GET", "/api/v1/mcp-servers/{server_id}", "McpServersService", "mcp_server.read"
    ),
    DenialGuardRoute(
        "PATCH", "/api/v1/mcp-servers/{server_id}", "McpServersService", "mcp_server.update"
    ),
    DenialGuardRoute(
        "DELETE", "/api/v1/mcp-servers/{server_id}", "McpServersService", "mcp_server.delete"
    ),
    DenialGuardRoute(
        "POST", "/api/v1/mcp-servers/{server_id}/test", "McpServersService", "mcp_server.test"
    ),
    DenialGuardRoute(
        "GET", "/api/v1/mcp-servers/{server_id}/tools", "McpServersService", "mcp_server.tools.read"
    ),
    DenialGuardRoute(
        "POST", "/api/v1/sources", "SourcesService", "source.create", "SourcesService"
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/sources/{source_id}/sync",
        "SourcesService",
        "source.sync",
        "SourcesService",
    ),
    DenialGuardRoute(
        "DELETE", "/api/v1/sources/{source_id}", "SourcesService", "source.delete", "SourcesService"
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/sources/{source_id}/connect",
        "ConnectorOAuthService",
        "source.connect",
        "ConnectorOAuthService",
    ),
    DenialGuardRoute("GET", "/api/v1/artifacts/{artifact_id}", "ArtifactsService", "artifact.read"),
    DenialGuardRoute("GET", "/api/v1/task-lists/{list_id}", "WorkTaskService", "task_list.read"),
    DenialGuardRoute(
        "POST", "/api/v1/task-lists/{list_id}/members", "WorkTaskService", "task_list.invite"
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/task-lists/{list_id}/members/{member_id}",
        "WorkTaskService",
        "task_list.revoke",
    ),
    DenialGuardRoute("GET", "/api/v1/task-lists/{list_id}/tasks", "WorkTaskService", "task.index"),
    DenialGuardRoute(
        "POST", "/api/v1/task-lists/{list_id}/tasks", "WorkTaskService", "task.create"
    ),
    DenialGuardRoute(
        "GET", "/api/v1/task-lists/{list_id}/tasks/{task_id}", "WorkTaskService", "task.read"
    ),
    DenialGuardRoute(
        "PATCH", "/api/v1/task-lists/{list_id}/tasks/{task_id}", "WorkTaskService", "task.update"
    ),
    DenialGuardRoute(
        "GET", "/api/v1/artifacts/{artifact_id}/content", "ArtifactsService", "artifact.download"
    ),
    DenialGuardRoute(
        "DELETE", "/api/v1/artifacts/{artifact_id}", "ArtifactsService", "artifact.delete"
    ),
    DenialGuardRoute(
        "GET", "/api/v1/saved-searches/{saved_search_id}", "SavedSearchService", "saved_search.read"
    ),
    DenialGuardRoute(
        "PATCH",
        "/api/v1/saved-searches/{saved_search_id}",
        "SavedSearchService",
        "saved_search.update",
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/saved-searches/{saved_search_id}",
        "SavedSearchService",
        "saved_search.delete",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/run-deliveries/{delivery_id}/read",
        "RunDeliveryService",
        "run.delivery.read",
    ),
    DenialGuardRoute(
        "GET", "/api/v1/admin/groups/{group_id}", "GroupsService", "group.read", "require_roles"
    ),
    DenialGuardRoute(
        "PATCH", "/api/v1/admin/groups/{group_id}", "GroupsService", "group.update", "require_roles"
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/admin/groups/{group_id}",
        "GroupsService",
        "group.delete",
        "require_roles",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/admin/groups/{group_id}/members",
        "GroupsService",
        "group.members.read",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/groups/{group_id}/members",
        "GroupsService",
        "group.member.add",
        "require_roles",
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/admin/groups/{group_id}/members/{member_id}",
        "GroupsService",
        "group.member.remove",
        "require_roles",
    ),
    DenialGuardRoute(
        "PATCH",
        "/api/v1/admin/llm-providers/{provider_id}",
        "LlmProviderService",
        "llm_provider.update",
        "require_roles",
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/admin/llm-providers/{provider_id}",
        "LlmProviderService",
        "llm_provider.delete",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/llm-providers/{provider_id}/refresh",
        "LlmProviderService",
        "llm_provider.refresh",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/llm-providers/{provider_id}/test-connection",
        "LlmProviderService",
        "llm_provider.test_connection",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/members/{member_id}/attest-identity",
        "AdminService",
        "user.identity.attest",
        "require_roles",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/admin/identity/providers/{provider_id}",
        "IdentityProviderService",
        "identity_provider.read",
        "require_roles",
    ),
    DenialGuardRoute(
        "PUT",
        "/api/v1/admin/identity/providers/{provider_id}",
        "IdentityProviderService",
        "identity_provider.update",
        "require_roles",
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/admin/identity/providers/{provider_id}",
        "IdentityProviderService",
        "identity_provider.delete",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/identity/providers/{provider_id}/test",
        "IdentityProviderService",
        "identity_provider.test",
        "require_roles",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/admin/identity/domains/{domain_id}/verify",
        "IdentityProviderService",
        "tenant_domain.verify",
        "require_roles",
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/admin/identity/domains/{domain_id}",
        "IdentityProviderService",
        "tenant_domain.delete",
        "require_roles",
    ),
    DenialGuardRoute(
        "PUT",
        "/api/v1/admin/members/{member_id}/break-glass",
        "IdentityProviderService",
        "user.break_glass.update",
        "require_roles",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/admin/scim-tokens/{token_id}",
        "ScimTokenService",
        "scim_token.read",
        "require_roles",
    ),
    DenialGuardRoute(
        "DELETE",
        "/api/v1/admin/scim-tokens/{token_id}",
        "ScimTokenService",
        "scim_token.revoke",
        "require_roles",
    ),
    DenialGuardRoute(
        "PUT",
        "/api/v1/admin/bots/{platform}",
        "BotAdminService",
        "bot_policy.update",
        "require_roles",
    ),
    # Knowledge Factory (ADR-0046, #1099).
    DenialGuardRoute(
        "GET",
        "/api/v1/knowledge/flags/{flag_id}",
        "KnowledgeFactoryService",
        "knowledge.flag.read",
    ),
    DenialGuardRoute(
        "PATCH",
        "/api/v1/knowledge/flags/{flag_id}",
        "KnowledgeFactoryService",
        "knowledge.flag.triage",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/knowledge/proposals/{proposal_id}",
        "KnowledgeFactoryService",
        "knowledge.proposal.read",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/knowledge/proposals/{proposal_id}/stage",
        "KnowledgeFactoryService",
        "knowledge.proposal.stage",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/knowledge/proposals/{proposal_id}/submit",
        "KnowledgeFactoryService",
        "knowledge.proposal.submit",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/knowledge/proposals/{proposal_id}/decisions",
        "KnowledgeFactoryService",
        "knowledge.proposal.decide",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/knowledge/proposals/{proposal_id}/promote",
        "KnowledgeFactoryService",
        "knowledge.proposal.promote",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/knowledge/proposals/{proposal_id}/rollback",
        "KnowledgeFactoryService",
        "knowledge.proposal.rollback",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/skills/{skill_id}",
        "KnowledgeFactoryService",
        "knowledge.skill.read",
    ),
    DenialGuardRoute(
        "GET",
        "/api/v1/skills/{skill_id}/versions",
        "KnowledgeFactoryService",
        "knowledge.skill.versions.read",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/skills/{skill_id}/rollback",
        "KnowledgeFactoryService",
        "knowledge.skill.rollback",
    ),
    DenialGuardRoute(
        "POST",
        "/api/v1/web-imports/commit",
        "WebImportService",
        "web_import.commit",
        "require_roles",
    ),
    # Approved connector & MCP server recommendations (spec 0058, #1018): every
    # body-selected `connected_source_ids` entry must be caller-visible.
    DenialGuardRoute(
        "POST",
        "/api/v1/recommendations/integrations",
        "IntegrationRecommendationService",
        "integration.recommend",
    ),
)


__all__ = [
    "DIRECT_RESOURCE_DENIAL_GUARDS",
    "DIRECT_RESOURCE_SERVICE_GUARDS",
    "EXPLICIT_GUARDED_NON_TARGET_ROUTES",
    "NON_RESOURCE_DENIAL_SEAMS",
    "RETIRED_RESOURCE_ROUTES",
    "DenialGuardRoute",
]
