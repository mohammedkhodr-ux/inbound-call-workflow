"""widen operator idempotency keys to varchar(275)

Revision ID: e8b3f1a9c2d4
Revises: c7a1f4a2b9d3
Create Date: 2026-12-23 14:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8b3f1a9c2d4"
down_revision: str | Sequence[str] | None = "c7a1f4a2b9d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The approved raw Idempotency-Key header range is 1-255 characters. The computed
    # operator:work-note:<header> and operator:escalation:<header> keys reach 274 and 275
    # characters, so both persistence columns must hold the full computed key.
    op.alter_column(
        "ticket_actions",
        "idempotency_key",
        existing_type=sa.String(length=255),
        type_=sa.String(length=275),
        existing_nullable=False,
    )
    op.alter_column(
        "operator_audit_events",
        "idempotency_key",
        existing_type=sa.String(length=255),
        type_=sa.String(length=275),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Reverting to varchar(255) fails if any row holds a computed key longer than 255
    # characters; such rows can only exist while the widened columns are in use.
    op.alter_column(
        "operator_audit_events",
        "idempotency_key",
        existing_type=sa.String(length=275),
        type_=sa.String(length=255),
        existing_nullable=True,
    )
    op.alter_column(
        "ticket_actions",
        "idempotency_key",
        existing_type=sa.String(length=275),
        type_=sa.String(length=255),
        existing_nullable=False,
    )
