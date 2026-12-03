"""Synthetic fixtures for the published document, category, version and chunk contracts."""

from datetime import date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY

from retrieval import KnowledgeTables


SHANGHAI = ZoneInfo("Asia/Shanghai")
LAST_SECOND = datetime(2026, 12, 3, 23, 59, 59, tzinfo=SHANGHAI)
NEXT_DAY = LAST_SECOND + timedelta(seconds=1)
ORG, SITE, OTHER_SITE, ACTOR, OWNER_A, OWNER_B, OTHER_ORG, SPACE, MEMBER_SPACE = (UUID(int=i) for i in range(1, 10))
POLICY, REVIEW, CURRENT, REMOVED, DRAFT, FOREIGN, FOREIGN_ORG, ROLE_HIDDEN, EXPIRED = (
    UUID(int=i) for i in range(11, 20)
)
POLICY_CATEGORY, STANDARD_CATEGORY, FOREIGN_CATEGORY = (UUID(int=i) for i in range(21, 24))
CATEGORY_CODE = "fixture_external_policy"


metadata = sa.MetaData()


def common():
    return (
        sa.Column("id", sa.Uuid(), primary_key=True), sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid()), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False), sa.Column("updated_at", sa.DateTime(timezone=True),
                                                                       nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )


categories = sa.Table(
    "kb_category", metadata, *common(), sa.Column("code", sa.Text(), nullable=False),
    sa.Column("name", sa.Text(), nullable=False),
)

spaces = sa.Table(
    "kb_space", metadata, *common(), sa.Column("audience", sa.Text(), nullable=False),
)

docs = sa.Table(
    "kb_document", metadata, *common(), sa.Column("space_id", sa.Uuid(), nullable=False),
    sa.Column("category_id", sa.Uuid(), sa.ForeignKey("kb_category.id"), nullable=False),
    sa.Column("title", sa.Text(), nullable=False), sa.Column("owner_staff_id", sa.Uuid(), nullable=False),
    sa.Column("audience", sa.Text(), nullable=False), sa.Column("visibility_roles", ARRAY(sa.Text()), nullable=False),
    sa.Column("visibility_sites", ARRAY(sa.Uuid()), nullable=False), sa.Column("effective_from", sa.Date()),
    sa.Column("effective_to", sa.Date()), sa.Column("review_cycle_days", sa.Integer()),
    sa.Column("next_review_at", sa.DateTime(timezone=True)), sa.Column("status", sa.Text(), nullable=False),
    sa.Column("current_version_id", sa.Uuid()), sa.Column("source_type", sa.Text(), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'active', 'review_overdue', 'expired', 'offline')"),
)

versions = sa.Table(
    "kb_document_version", metadata, *common(),
    sa.Column("document_id", sa.Uuid(), sa.ForeignKey("kb_document.id"), nullable=False),
    sa.Column("version_no", sa.Integer(), nullable=False), sa.Column("is_current", sa.Boolean(), nullable=False),
)

chunks = sa.Table(
    "kb_chunk", metadata, *common(), sa.Column("version_id", sa.Uuid(), sa.ForeignKey("kb_document_version.id"),
                                              nullable=False),
    sa.Column("document_id", sa.Uuid(), sa.ForeignKey("kb_document.id"), nullable=False),
    sa.Column("seq", sa.Integer(), nullable=False), sa.Column("heading_path", ARRAY(sa.Text()), nullable=False),
    sa.Column("text", sa.Text(), nullable=False), sa.Column("page_from", sa.Integer()),
    sa.Column("page_to", sa.Integer()), sa.Column("is_active", sa.Boolean(), nullable=False),
    sa.Column("audience", sa.Text(), nullable=False), sa.Column("visibility_roles", ARRAY(sa.Text()), nullable=False),
    sa.Column("visibility_sites", ARRAY(sa.Uuid()), nullable=False),
)

KB = KnowledgeTables(docs, categories, versions, chunks)


def record(identifier, org=ORG, site=SITE):
    created = LAST_SECOND - timedelta(days=30)
    return {"id": identifier, "org_id": org, "site_id": site, "created_by": ACTOR,
            "created_at": created, "updated_at": created, "deleted_at": None}


def vid(document):
    return UUID(int=document.int + 1000)


def cid(document):
    return UUID(int=document.int + 2000)


def doc(document, **changes):
    return record(document) | {
        "space_id": SPACE, "category_id": STANDARD_CATEGORY, "title": f"虚构知识 {document.int}",
        "owner_staff_id": OWNER_A, "audience": "internal", "visibility_roles": [], "visibility_sites": [],
        "effective_to": None, "next_review_at": None, "status": "active", "current_version_id": vid(document),
        "source_type": "upload",
    } | changes


def staff_visibility(roles=("sales_rep",), site=SITE):
    return sa.and_(docs.c.space_id == SPACE, chunks.c.audience.in_(("internal", "member")),
                   sa.or_(sa.func.cardinality(chunks.c.visibility_roles) == 0, chunks.c.visibility_roles.overlap(roles)),
                   sa.or_(sa.func.cardinality(chunks.c.visibility_sites) == 0, chunks.c.visibility_sites.any(site)))


def populate(db):
    rows = [
        doc(POLICY, category_id=POLICY_CATEGORY, effective_to=date(2026, 12, 3), next_review_at=NEXT_DAY),
        doc(REVIEW, site_id=None, owner_staff_id=OWNER_B, next_review_at=LAST_SECOND),
        doc(CURRENT, effective_to=date(2025, 1, 1), next_review_at=NEXT_DAY),
        doc(REMOVED, deleted_at=LAST_SECOND, category_id=POLICY_CATEGORY, effective_to=date(2025, 1, 1)),
        doc(DRAFT, status="draft", category_id=POLICY_CATEGORY, effective_to=date(2025, 1, 1)),
        doc(FOREIGN, site_id=OTHER_SITE), doc(FOREIGN_ORG, org_id=OTHER_ORG, site_id=None, category_id=FOREIGN_CATEGORY),
        doc(ROLE_HIDDEN, visibility_roles=["sales_supervisor"], visibility_sites=[SITE]), doc(EXPIRED, status="expired"),
    ]
    db.execute(sa.insert(categories), [
        record(POLICY_CATEGORY, site=None) | {"code": CATEGORY_CODE, "name": "外部政策信息"},
        record(STANDARD_CATEGORY, site=None) | {"code": "fixture_standard", "name": "普通文档"},
        record(FOREIGN_CATEGORY, org=OTHER_ORG, site=None) | {"code": CATEGORY_CODE, "name": "其他组织政策"},
    ])
    db.execute(sa.insert(spaces), [
        record(SPACE, site=None) | {"audience": "internal"},
        record(MEMBER_SPACE, site=None) | {"audience": "member"},
    ])
    db.execute(sa.insert(docs), rows)
    for item in rows:
        key, org, site = (item[field] for field in ("id", "org_id", "site_id"))
        version = vid(key)
        db.execute(sa.insert(versions).values(**record(version, org, site), document_id=key, version_no=1, is_current=True))
        db.execute(sa.insert(chunks).values(
            **record(cid(key), org, site), document_id=key, version_id=version, seq=1,
            heading_path=["虚构章节"], text=f"合成内容 {key.int}", page_from=1, page_to=1, is_active=True,
            audience=item["audience"], visibility_roles=item["visibility_roles"], visibility_sites=item["visibility_sites"],
        ))
    db.execute(sa.insert(versions).values(**record(UUID(int=2013)), document_id=CURRENT, version_no=0, is_current=False))
    db.execute(sa.insert(chunks).values(
        **record(UUID(int=3013)), document_id=CURRENT, version_id=UUID(int=2013), seq=1,
        heading_path=[], text="历史版本，不能参与答案", is_active=True, audience="internal",
        visibility_roles=[], visibility_sites=[],
    ))
    db.execute(sa.insert(chunks).values(
        **record(UUID(int=4013)), document_id=CURRENT, version_id=vid(CURRENT), seq=2,
        heading_path=[], text="已停用切片，不能参与答案", is_active=False, audience="internal",
        visibility_roles=[], visibility_sites=[],
    ))
