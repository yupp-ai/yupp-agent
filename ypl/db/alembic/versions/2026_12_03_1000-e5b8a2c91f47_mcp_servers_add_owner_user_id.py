"""mcp_servers: add owner_user_id for user-added MCPs

Users can now add any MCP server on Lit's My MCPs page.  Those rows are
private to the user who added them; ``owner_user_id`` records who that is.
NULL keeps every existing (admin-registered) server shared as before.

Revision ID: e5b8a2c91f47
Revises: c3d9e2a71b4f
Create Date: 2026-12-03 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5b8a2c91f47"
down_revision: str | None = "c3d9e2a71b4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("mcp_servers", sa.Column("owner_user_id", sa.Text(), nullable=True))
    op.create_foreign_key(
        op.f("fk_mcp_servers_owner_user_id_users"),
        "mcp_servers",
        "users",
        ["owner_user_id"],
        ["user_id"],
        ondelete="CASCADE",
    )
    op.create_index(op.f("ix_mcp_servers_owner_user_id"), "mcp_servers", ["owner_user_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_mcp_servers_owner_user_id"), table_name="mcp_servers")
    op.drop_constraint(op.f("fk_mcp_servers_owner_user_id_users"), "mcp_servers", type_="foreignkey")
    op.drop_column("mcp_servers", "owner_user_id")
