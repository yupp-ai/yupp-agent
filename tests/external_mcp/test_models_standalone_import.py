"""``ypl.db.external_mcp`` must resolve its foreign keys when imported on its own.

Streamlit runs each page script standalone, so on a fresh Lit process a visit
straight to ``/my_mcps`` imports only the modules that page names.  If a model
here points at a table whose module nobody imported, the first flush fails with
``NoReferencedTableError`` (seen when adding an API-key MCP: the grant writes an
``McpGrantEvent``, whose FK targets ``agent_sessions``).

Runs in a subprocess: the test process has usually imported every model already.
"""

import subprocess
import sys

_SCRIPT = """
from ypl.db.external_mcp import (
    McpGrantEvent, McpServer, McpServerAgent, McpServerRoleAccess, McpServerSecrets, McpUserGrant,
)
for model in (McpGrantEvent, McpServer, McpServerAgent, McpServerRoleAccess, McpServerSecrets, McpUserGrant):
    for fk in model.__table__.foreign_keys:
        fk.column  # raises NoReferencedTableError if the target table is not registered
print("ok")
"""


def test_external_mcp_models_resolve_foreign_keys_standalone() -> None:
    result = subprocess.run([sys.executable, "-c", _SCRIPT], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("ok")
