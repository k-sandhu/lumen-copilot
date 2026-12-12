"""Guard the system sentinel before every UUID conversion (#644)."""

from alembic import op

revision = "0059_rls_sentinel"
down_revision = "0058_home_layout"
branch_labels = None
depends_on = None

# Frozen from pg_policies at 0058. The legacy embedding archive already
# guards both values. Do not discover or alter operator-installed policies.
_TABLES = (
    "artifacts",
    "assistant_versions",
    "assistants",
    "audit_events",
    "chat_sessions",
    "chunks",
    "citations",
    "code_runs",
    "collections",
    "document_uploads",
    "documents",
    "grants",
    "group_members",
    "groups",
    "llm_providers",
    "llm_usage",
    "mcp_servers",
    "messages",
    "recent_searches",
    "refresh_tokens",
    "run_deliveries",
    "run_steps",
    "runs",
    "sandbox_sessions",
    "saved_searches",
    "schedules",
    "secrets",
    "session_summaries",
    "source_handles",
    "sources",
    "tenant_autonomy_policy",
    "tenant_sandbox_policy",
    "tenant_tool_policy",
    "tool_invocations",
    "transcript_segments",
    "transcript_speakers",
    "transcription_checkpoints",
    "user_preferences",
    "users",
    "web_citations",
)
_SETTING = "current_setting('app.tenant_id', true)"
_PREVIOUS = f"{_SETTING} = 'bypass' OR tenant_id = {_SETTING}::uuid"
_GUARDED = (
    f"{_SETTING} = 'bypass' OR tenant_id = " f"NULLIF(NULLIF({_SETTING}, ''), 'bypass')::uuid"
)


def _replace(predicate: str) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    for table in _TABLES:
        op.execute(
            f"ALTER POLICY rls_{table} ON {table} " f"USING ({predicate}) WITH CHECK ({predicate})"
        )


def upgrade() -> None:
    _replace(_GUARDED)


def downgrade() -> None:
    _replace(_PREVIOUS)
