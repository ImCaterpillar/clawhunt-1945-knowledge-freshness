"""Storage owned by the knowledge freshness worker."""

from sqlalchemy import Column, Date, DateTime, Index, MetaData, String, Table, Uuid, func


metadata = MetaData()
LEASE_NAME = "knowledge-freshness-daily"

job_lease = Table(
    "kb_freshness_job_lease",
    metadata,
    Column("name", String(64), primary_key=True),
    Column("last_completed_at", DateTime(timezone=True)),
)

outbox = Table(
    "kb_freshness_notice_outbox",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("org_id", Uuid, nullable=False),
    Column("site_id", Uuid),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("created_by", Uuid, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("deleted_at", DateTime(timezone=True)),
    Column("document_id", Uuid, nullable=False),
    Column("owner_id", Uuid, nullable=False),
    Column("business_date", Date, nullable=False),
    Column("new_status", String(24), nullable=False),
    Column("sent_at", DateTime(timezone=True)),
)
Index(
    "kb_freshness_notice_pending",
    outbox.c.created_at,
    outbox.c.id,
    postgresql_where=outbox.c.sent_at.is_(None) & outbox.c.deleted_at.is_(None),
)
