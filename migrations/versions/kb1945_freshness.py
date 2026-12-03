"""Install the freshness lease and notification outbox."""

from alembic import op
import sqlalchemy as sa


revision = "kb1945_freshness"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    lease = op.create_table(
        "kb_freshness_job_lease",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("last_completed_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(lease, [{"name": "knowledge-freshness-daily"}])
    op.create_table(
        "kb_freshness_notice_outbox",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("new_status", sa.String(24), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "kb_freshness_notice_pending",
        "kb_freshness_notice_outbox",
        ["created_at", "id"],
        postgresql_where=sa.text("sent_at IS NULL AND deleted_at IS NULL"),
    )


def downgrade():
    op.drop_table("kb_freshness_notice_outbox")
    op.drop_table("kb_freshness_job_lease")
