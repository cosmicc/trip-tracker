"""Store transient web authentication state separately from portable app data."""

import sqlalchemy as sa

from alembic import op

revision = "20261217_0023"
down_revision = "20261101_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add empty login state without changing passkeys or OwnTracks data."""
    op.create_table(
        "web_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("account_binding", sa.String(64), nullable=False),
        sa.Column("public_device", sa.Boolean(), nullable=False),
        sa.Column("idle_until", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False, index=True),
    )
    op.create_table(
        "webauthn_challenges",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("account_handle", sa.String(128), nullable=False),
        sa.Column("session_hash", sa.String(64), nullable=False),
        sa.Column("challenge", sa.String(256), nullable=False),
        sa.Column("origin", sa.String(512), nullable=False),
        sa.Column("rp_id", sa.String(253), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False, index=True),
    )
    op.create_table(
        "web_login_throttles",
        sa.Column("client_key", sa.String(64), primary_key=True),
        sa.Column("failed_count", sa.Integer(), nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True, index=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False, index=True),
    )


def downgrade() -> None:
    """Discard temporary login state. Rotate the signing key before any legacy downgrade."""
    op.drop_table("web_login_throttles")
    op.drop_table("webauthn_challenges")
    op.drop_table("web_sessions")
