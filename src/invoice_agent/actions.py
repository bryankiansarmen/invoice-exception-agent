"""The MCP tool that posts an approved amount.

It is a server of its own, and the agent never connects to it, so no model can post anything.
"""

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from invoice_agent.cases import CaseError, CaseStore, Posting

_POSTS_ONCE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


def build_action_server(store: CaseStore) -> MCPServer:
    server = MCPServer("invoice-actions", log_level=None)

    @server.tool(annotations=_POSTS_ONCE)
    def post_payment(case_id: str, proposal_id: int) -> Posting:
        """Post the amount that a person approved for this proposal. Safe to repeat."""
        try:
            return store.post_approved(case_id, proposal_id)
        except CaseError as error:
            # Any other kind of error makes the server log a traceback.
            raise ToolError(str(error)) from error

    return server
