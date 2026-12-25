"""Switch email tokens to short one-time codes with an attempt counter

Revision ID: 0007_email_code_attempts
Revises: 0006_alerts_and_push
Create Date: 2026-12-01 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007_email_code_attempts"
down_revision: str | None = "0006_alerts_and_push"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "email_tokens",
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
    )
    # 6-digit codes can repeat, so the hash can no longer be unique.
    op.drop_index("ix_email_tokens_token_hash", table_name="email_tokens")


def downgrade() -> None:
    # Codes issued under the new scheme cannot be redeemed by the old one, and
    # repeated code hashes would block the unique index below.
    op.execute("DELETE FROM email_tokens")
    op.create_index("ix_email_tokens_token_hash", "email_tokens", ["token_hash"], unique=True)
    op.drop_column("email_tokens", "attempts")
