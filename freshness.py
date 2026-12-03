"""Daily knowledge transitions and durable owner notifications."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import Table, and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine

from freshness_schema import LEASE_NAME, job_lease, outbox


NOTICE_PREFIX = "注意：部分来源已过复审期"
NO_SOURCES = "未找到符合时效要求的知识来源。"


def policy_mode(value: str | None = None) -> str:
    mode = os.environ.get("KB_OVERDUE_POLICY", "exclude") if value is None else value
    if mode not in ("exclude", "label"):
        raise ValueError("KB_OVERDUE_POLICY must be exclude or label")
    return mode


def clock(now=None, zone=None):
    now = datetime.now(timezone.utc) if now is None else now
    if now.utcoffset() is None:
        raise ValueError("now must have an explicit timezone")
    zone = ZoneInfo(os.environ.get("KB_TIMEZONE", "Asia/Shanghai")) if zone is None else zone
    return now, now.astimezone(zone).date()


def external_policy_code(value=None):
    code = os.environ.get("KB_POLICY_CATEGORY_CODE", "") if value is None else value
    if not code.strip():
        raise ValueError("KB_POLICY_CATEGORY_CODE must name the external-policy category")
    return code.strip()


def policy_category_rows(categories, code):
    return select(categories.c.id).where(categories.c.code == code, categories.c.deleted_at.is_(None))


def validate_category(db, categories, code):
    if db.scalar(policy_category_rows(categories, code).limit(1)) is None:
        raise ValueError("KB_POLICY_CATEGORY_CODE was not found in kb_category")


def past_policy_end(documents, categories, category_code, today):
    external_category = policy_category_rows(categories, category_code).where(
        categories.c.id == documents.c.category_id,
        categories.c.org_id == documents.c.org_id,
        or_(categories.c.site_id.is_(None), categories.c.site_id == documents.c.site_id),
    ).correlate(documents).exists()
    return and_(documents.c.effective_to.is_not(None), documents.c.effective_to < today, external_category)


def overdue_at(documents, now):
    review_due = and_(documents.c.next_review_at.is_not(None), documents.c.next_review_at < now)
    return or_(documents.c.status == "review_overdue", review_due)


@dataclass(frozen=True)
class Notice:
    id: UUID
    org_id: UUID
    site_id: UUID | None
    document_id: UUID
    owner_id: UUID
    new_status: str


@dataclass(frozen=True)
class RunResult:
    lease_acquired: bool
    transitioned: int = 0
    notified: int = 0


class NoticeDeliveryError(RuntimeError):
    """One or more notices remain unacknowledged after a relay pass."""


LEASE_KEY = func.hashtextextended(LEASE_NAME, 0)


def _acquire(db: Connection) -> bool:
    with db.begin():
        if db.scalar(select(job_lease.c.name).where(job_lease.c.name == LEASE_NAME)) is None:
            raise RuntimeError("The knowledge freshness migration has not seeded the lease")
        return bool(db.scalar(select(func.pg_try_advisory_lock(LEASE_KEY))))


def _release(db: Connection) -> None:
    # Never reconnect or return a pooled connection that might still own the lock.
    if db.invalidated:
        return
    try:
        with db.begin():
            released = db.scalar(select(func.pg_advisory_unlock(LEASE_KEY)))
        if not released:
            db.invalidate()
    except Exception:
        if not db.invalidated:
            db.invalidate()
        raise


def _transition(db, documents, categories, category_code, now, today, actor) -> int:
    offline = past_policy_end(documents, categories, category_code, today)
    overdue = and_(documents.c.status == "active", overdue_at(documents, now))
    changed = db.execute(
        update(documents)
        .where(
            documents.c.deleted_at.is_(None),
            or_(and_(documents.c.status.in_(("active", "review_overdue", "expired")), offline), overdue),
        )
        .values(status=case((offline, "offline"), else_="review_overdue"), updated_at=now)
        .returning(documents.c.id, documents.c.org_id, documents.c.site_id,
                   documents.c.owner_staff_id, documents.c.status)
    ).mappings().all()
    if changed:
        events = []
        for row in changed:
            scope = row["site_id"] or "shared"
            key = f"kb-freshness/{row['org_id']}/{scope}/{row['id']}/{row['status']}/{today}"
            events.append({
                "id": uuid5(NAMESPACE_URL, key), "org_id": row["org_id"], "site_id": row["site_id"],
                "document_id": row["id"], "owner_id": row["owner_staff_id"], "business_date": today,
                "new_status": row["status"], "created_by": actor, "created_at": now, "updated_at": now,
            })
        db.execute(insert(outbox).on_conflict_do_nothing(index_elements=[outbox.c.id]), events)
    return len(changed)


def _notify_pending(db: Connection, notify: Callable[[Notice], None]) -> int:
    with db.begin():
        pending = db.execute(
            select(outbox.c.id, outbox.c.org_id, outbox.c.site_id, outbox.c.document_id,
                   outbox.c.owner_id, outbox.c.new_status)
            .where(outbox.c.sent_at.is_(None), outbox.c.deleted_at.is_(None))
            .order_by(outbox.c.created_at, outbox.c.id)
        ).mappings().all()
    sent = 0
    failed = []
    for row in pending:
        # Confirm that the same leased database session is alive before calling the adapter.
        with db.begin():
            db.execute(select(1))
        try:
            notify(Notice(**row))
        except Exception as error:
            failed.append((row["id"], type(error).__name__))
            continue
        with db.begin():
            db.execute(update(outbox).where(outbox.c.id == row["id"])
                       .values(sent_at=func.clock_timestamp(), updated_at=func.clock_timestamp()))
        sent += 1
    if failed:
        codes = ", ".join(f"{ident}: {kind}" for ident, kind in failed)
        raise NoticeDeliveryError(f"{len(failed)} notice attempt(s) failed: {codes}")
    return sent


def run_daily(
    engine: Engine, documents: Table, categories: Table, actor: UUID,
    notify: Callable[[Notice], None], *, now: datetime | None = None,
    zone: ZoneInfo | None = None, category_code: str | None = None,
) -> RunResult:
    """Run transitions and relay on the PostgreSQL session that owns the lease."""
    now, today = clock(now, zone)
    policy_mode()
    code = external_policy_code(category_code)
    with engine.connect() as db:
        if not _acquire(db):
            return RunResult(False)
        try:
            with db.begin():
                validate_category(db, categories, code)
                count = _transition(db, documents, categories, code, now, today, actor)
            delivered = _notify_pending(db, notify)
            with db.begin():
                db.execute(update(job_lease).where(job_lease.c.name == LEASE_NAME).values(last_completed_at=now))
            return RunResult(True, count, delivered)
        finally:
            _release(db)
