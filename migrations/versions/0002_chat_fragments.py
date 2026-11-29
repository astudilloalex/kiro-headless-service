"""Private provisional chat text shared by API and worker."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_fragments",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column(
            "job_id", sa.String(36), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("content", sa.Text(), nullable=False),
    )
    op.create_index("ix_chat_fragments_job_id_id", "chat_fragments", ["job_id", "id"])


def downgrade() -> None:
    op.drop_table("chat_fragments")
