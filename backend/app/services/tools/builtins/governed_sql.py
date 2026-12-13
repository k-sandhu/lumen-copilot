"""Private SQL tools. The prompt cannot pick a source or substitute reviewed SQL."""

from typing import Any

from app.domain.tools import ERROR_NOT_PERMITTED, ToolHandlerResult
from app.services.tools.types import ToolContext, ToolDefinition

PLAN = "plan_governed_sql"
EXECUTE = "execute_governed_sql"


def _definition(name: str, description: str) -> ToolDefinition:
    async def invoke(arguments: dict[str, Any], context: ToolContext) -> ToolHandlerResult:
        if arguments or context.governed_sql is None:
            return ToolHandlerResult(
                ok=False,
                error=ERROR_NOT_PERMITTED,
                content="Choose a database view in a private database turn first.",
            )
        return await context.governed_sql(name, context.principal)

    return ToolDefinition(
        name=name,
        description=description,
        json_schema={
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        handler=invoke,
        default_offered=False,
        timeout_seconds=35,
    )


TOOLS = (
    _definition(PLAN, "Draft a read-only SELECT for the question and view selected in chat."),
    _definition(EXECUTE, "Run the reviewed read-only SELECT and cite exact database cells."),
)
