from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
import json
import os
import subprocess
import sys
from threading import Event
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa

from fixture_knowledge import (
    ACTOR, CATEGORY_CODE, CURRENT, DRAFT, EXPIRED, FOREIGN, FOREIGN_ORG, LAST_SECOND, MEMBER_SPACE, NEXT_DAY,
    ORG, OWNER_A, OWNER_B, POLICY, REMOVED, REVIEW, ROLE_HIDDEN, SHANGHAI, SITE, SPACE,
    KB, categories, chunks, cid, docs, metadata, populate, spaces, staff_visibility, versions,
)
from freshness import NO_SOURCES, NOTICE_PREFIX, NoticeDeliveryError, policy_mode, run_daily
from freshness_schema import job_lease, outbox
from notification_stub import NotificationStub
from retrieval import Scope, answer_question, select_eligible_chunks


SCOPE = Scope(ORG, SITE)
VISIBLE_IDS = (REVIEW, POLICY, CURRENT, FOREIGN, FOREIGN_ORG, REMOVED, DRAFT, ROLE_HIDDEN, EXPIRED)
STALE = (UUID(int=3013), UUID(int=4013))


@pytest.fixture(scope="module")
def engine():
    db = sa.create_engine(os.environ["KB_DATABASE_URL"], hide_parameters=True)
    with db.begin() as conn:
        metadata.create_all(conn)
    try:
        yield db
    finally:
        db.dispose()


@pytest.fixture(autouse=True)
def examples(engine, monkeypatch):
    monkeypatch.setenv("KB_TIMEZONE", "Asia/Shanghai")
    monkeypatch.setenv("KB_POLICY_CATEGORY_CODE", CATEGORY_CODE)
    monkeypatch.setenv("KB_OVERDUE_POLICY", "exclude")
    with engine.begin() as db:
        for table in (outbox, chunks, versions, docs, categories, spaces):
            db.execute(sa.delete(table))
        db.execute(sa.update(job_lease).values(last_completed_at=None))
        populate(db)


def once(engine, notify, now=NEXT_DAY, **options):
    return run_daily(engine, docs, categories, ACTOR, notify, now=now, **options)


def statuses(engine):
    with engine.connect() as db:
        return dict(db.execute(sa.select(docs.c.id, docs.c.status)).all())


def outbox_rows(engine):
    with engine.connect() as db:
        return db.execute(sa.select(outbox).order_by(outbox.c.created_at, outbox.c.id)).mappings().all()


def test_policy_active_until_next_day_in_official_tables(engine):
    notify = NotificationStub()
    assert once(engine, notify, LAST_SECOND).transitioned == 0
    assert statuses(engine)[POLICY] == statuses(engine)[REVIEW] == "active"
    result = once(engine, notify)
    assert (result.transitioned, result.notified) == (2, 2)
    after = statuses(engine)
    assert after[POLICY] == "offline" and after[REVIEW] == "review_overdue"
    assert after[CURRENT] == after[REMOVED] == "active" and after[DRAFT] == "draft"
    assert after[EXPIRED] == "expired"
    with engine.connect() as db:
        assert db.scalar(sa.select(docs.c.updated_at).where(docs.c.id == POLICY)) == NEXT_DAY
    print(f"{LAST_SECOND.isoformat()} active -> {NEXT_DAY.isoformat()} offline; non-policy stays active")


@pytest.mark.parametrize("mode", ["exclude", "label"])
@pytest.mark.parametrize("persisted", [False, True], ids=["before-worker", "after-worker"])
def test_online_keyword_vector_source_and_answer_follow_policy(engine, monkeypatch, mode, persisted):
    monkeypatch.setenv("KB_OVERDUE_POLICY", mode)
    ranked_ids = (*map(cid, VISIBLE_IDS), *STALE, cid(REVIEW))
    seen = []

    def synthesize(sources):
        seen.extend(source.document_id.int for source in sources)
        return {
            "answer_markdown": " / ".join(source.text for source in sources), "refused": False, "trace_id": "fictional",
            "points": ["合成要点"], "citations": [
                {"n": number, "document_id": source.document_id, "chunk_id": source.chunk_id, "title": source.title,
                 "version_no": source.version_no, "heading_path": list(source.heading_path),
                 "page_from": source.page_from, "page_to": source.page_to, "excerpt": source.text, "expired": False}
                for number, source in enumerate(sources, 1)
            ],
        }

    with engine.connect() as db:
        cutoff = select_eligible_chunks(KB, SCOPE, staff_visibility(), now=LAST_SECOND)
        assert db.scalar(cutoff.with_only_columns(chunks.c.id).where(chunks.c.id == cid(POLICY))) == cid(POLICY)
    if persisted:
        assert once(engine, NotificationStub()).transitioned == 2
    with engine.connect() as db:
        due = select_eligible_chunks(KB, SCOPE, staff_visibility(), now=NEXT_DAY)
        term_vector = sa.func.to_tsvector("simple", chunks.c.text)
        query_terms = sa.func.plainto_tsquery("simple", "合成内容")
        rank = sa.func.ts_rank_cd(term_vector, query_terms)
        keyword_ids = db.scalars(due.with_only_columns(chunks.c.id).where(term_vector.op("@@")(query_terms))
                                .order_by(rank.desc(), chunks.c.id).limit(2)).all()
        vector_order = sa.case({cid(POLICY): 0, cid(REVIEW): 1, cid(ROLE_HIDDEN): 2, cid(CURRENT): 3},
                               value=chunks.c.id, else_=4)
        vector_ids = db.scalars(due.with_only_columns(chunks.c.id).order_by(vector_order).limit(2)).all()
        for item in (cid(POLICY), cid(FOREIGN), cid(ROLE_HIDDEN), *STALE):
            assert db.execute(due.where(chunks.c.id == item)).first() is None
        answer = answer_question(db, KB, SCOPE, staff_visibility(), ranked_ids, synthesize, now=NEXT_DAY)
    target = [REVIEW, CURRENT] if mode == "label" else [CURRENT]
    assert keyword_ids == vector_ids == list(map(cid, target))
    assert seen == [item.int for item in target]
    assert [item["document_id"] for item in answer["citations"]] == target
    assert answer["trace_id"] == "fictional" and answer["points"] == ["合成要点"]
    assert all(item["version_no"] == 1 and item["heading_path"] == ["虚构章节"] for item in answer["citations"])
    assert [item["expired"] for item in answer["citations"]] == ([True, False] if mode == "label" else [False])
    assert answer["answer_markdown"].startswith(NOTICE_PREFIX) == (mode == "label")
    stored = statuses(engine)
    expected_statuses = ("offline", "review_overdue") if persisted else ("active", "active")
    assert (stored[POLICY], stored[REVIEW]) == expected_statuses
    print(f"policy/review states={expected_statuses}; {mode} rank={[v.int for v in target]}, expired="
          f"{[item['expired'] for item in answer['citations']]}, prefix={mode == 'label'}")


def test_already_review_overdue_and_effective_review_reset(engine):
    with engine.begin() as db:
        db.execute(sa.update(docs).where(docs.c.id == REVIEW).values(status="review_overdue", next_review_at=None))
    with engine.connect() as db:
        query = select_eligible_chunks(KB, SCOPE, staff_visibility(), mode="label", now=LAST_SECOND)
        assert db.execute(query.where(chunks.c.id == cid(REVIEW))).mappings().one()["expired"] is True
    with engine.begin() as db:
        db.execute(sa.update(docs).where(docs.c.id == REVIEW).values(status="active", next_review_at=NEXT_DAY))
    with engine.connect() as db:
        query = select_eligible_chunks(KB, SCOPE, staff_visibility(), mode="exclude", now=LAST_SECOND)
        assert db.execute(query.where(chunks.c.id == cid(REVIEW))).mappings().one()["expired"] is False


def test_member_scope_and_shared_scope_cannot_bypass_visibility(engine):
    with engine.begin() as db:
        db.execute(sa.update(chunks).where(chunks.c.id.in_((cid(REVIEW), cid(CURRENT))))
                   .values(audience="member"))
    public_space = sa.and_(chunks.c.audience == "member", docs.c.space_id == SPACE)
    with engine.connect() as db:
        members = select_eligible_chunks(KB, SCOPE, public_space, mode="label", now=NEXT_DAY)
        assert set(db.scalars(members.with_only_columns(chunks.c.id))) == {cid(REVIEW), cid(CURRENT)}
        shared = select_eligible_chunks(KB, Scope(ORG, None), public_space, mode="label", now=NEXT_DAY)
        assert set(db.scalars(shared.with_only_columns(chunks.c.id))) == {cid(REVIEW)}


def test_member_space_permission_must_reference_the_document_space(engine):
    with engine.begin() as db:
        db.execute(sa.update(chunks).where(chunks.c.id.in_((cid(REVIEW), cid(CURRENT))))
                   .values(audience="member"))
        db.execute(sa.update(docs).where(docs.c.id == CURRENT).values(space_id=MEMBER_SPACE))

    with pytest.raises(ValueError, match="must correlate additional tables"):
        select_eligible_chunks(KB, SCOPE, sa.and_(chunks.c.audience == "member", spaces.c.audience == "member"),
                               mode="label", now=NEXT_DAY)

    allowed_space = sa.select(1).where(
        spaces.c.id == docs.c.space_id, spaces.c.org_id == docs.c.org_id,
        spaces.c.deleted_at.is_(None), spaces.c.audience == "member",
    ).correlate(docs).exists()
    visibility = sa.and_(chunks.c.audience == "member", allowed_space)
    with engine.connect() as db:
        members = select_eligible_chunks(KB, SCOPE, visibility, mode="label", now=NEXT_DAY)
        assert db.scalars(members.with_only_columns(chunks.c.id)).all() == [cid(CURRENT)]


def test_forbidden_or_missing_citation_refuses_host_response(engine):
    def fabricated(_):
        return {"answer_markdown": "虚构回答", "points": ["未授权正文"], "trace_id": "synthetic", "citations": [
            {"chunk_id": cid(FOREIGN), "document_id": FOREIGN},
        ]}

    with engine.connect() as db:
        response = answer_question(db, KB, SCOPE, staff_visibility(), (cid(CURRENT),), fabricated, now=NEXT_DAY)
        empty = answer_question(db, KB, SCOPE, staff_visibility(), (cid(POLICY),),
                                lambda _: pytest.fail("offline source reached host"), now=NEXT_DAY)
    assert response == {"answer_markdown": NO_SOURCES, "points": [], "citations": [],
                        "trace_id": "synthetic", "refused": True}
    assert empty["refused"] and empty["citations"] == []


def test_refused_host_response_discards_answer_and_preserves_metadata(engine):
    def refused(_):
        return {"answer_markdown": "无引证的正文", "points": ["无引证的要点"],
                "citations": [], "trace_id": "synthetic", "gap_id": "fixture-gap", "refused": True}

    with engine.connect() as db:
        response = answer_question(db, KB, SCOPE, staff_visibility(), (cid(CURRENT),), refused, now=NEXT_DAY)
    assert response == {"answer_markdown": NO_SOURCES, "points": [], "citations": [],
                        "trace_id": "synthetic", "gap_id": "fixture-gap", "refused": True}


def test_label_warns_when_overdue_context_was_used_even_if_only_fresh_citation_remains(engine):
    def host_answer(sources):
        assert sources[0].expired and not sources[1].expired
        fresh = sources[1]
        return {"answer_markdown": "已有核验的答案", "refused": False,
                "citations": [{"chunk_id": fresh.chunk_id, "document_id": fresh.document_id, "expired": True}]}

    with engine.connect() as db:
        response = answer_question(db, KB, SCOPE, staff_visibility(), (cid(REVIEW), cid(CURRENT)), host_answer,
                                   now=NEXT_DAY, mode="label")
    assert response["answer_markdown"] == NOTICE_PREFIX + "\n已有核验的答案"
    assert [item["expired"] for item in response["citations"]] == [False]


def test_same_day_worker_replay_has_two_notifications_then_none_including_shared_document(engine):
    notice = NotificationStub()
    first = once(engine, notice)
    journal = outbox_rows(engine)
    assert (first.transitioned, first.notified) == (2, 2)
    assert {(n.document_id, n.site_id, n.owner_id, n.new_status) for n in notice.receipts.values()} == {
        (POLICY, SITE, OWNER_A, "offline"), (REVIEW, None, OWNER_B, "review_overdue"),
    }
    noop = NotificationStub()
    second = once(engine, noop)
    assert (second.transitioned, second.notified) == (0, 0)
    assert not noop.receipts and outbox_rows(engine) == journal
    assert all(x["sent_at"] is not None for x in journal)
    print("same day transitions 2/0, sends 2/0; shared site NULL owner acknowledged")


def test_second_notice_failure_preserves_first_ack_and_retry_uses_same_key(engine):
    attempts, accepted = [], NotificationStub()

    def adapter(notice):
        attempts.append(notice.id)
        accepted(notice)
        if len(attempts) == 2:
            raise OSError("fictional lost acknowledgement")

    with pytest.raises(NoticeDeliveryError, match="1 notice attempt"):
        once(engine, adapter)
    assert len(attempts) == 2
    first, second = attempts
    after = {row["id"]: row["sent_at"] for row in outbox_rows(engine)}
    assert after[first] is not None and after[second] is None
    outcome = once(engine, adapter)
    assert (outcome.transitioned, outcome.notified) == (0, 1)
    assert attempts == [first, second, second] and set(accepted.receipts) == {first, second}
    assert all(row["sent_at"] is not None for row in outbox_rows(engine))
    print("selective failure: first ACK persisted, second retried with the identical event key")


def test_an_unsent_first_notice_does_not_block_second(engine):
    attempted = []

    def adapter(notice):
        attempted.append(notice.id)
        if len(attempted) == 1:
            raise OSError("first simulated transport error")

    with pytest.raises(NoticeDeliveryError):
        once(engine, adapter)
    rows = {row["id"]: row["sent_at"] for row in outbox_rows(engine)}
    assert rows[attempted[0]] is None and rows[attempted[1]] is not None
    once(engine, adapter)
    assert attempted[2:] == attempted[:1]


def test_competing_session_cannot_process_during_outbox_send(engine):
    entered, release = Event(), Event()
    accepted = NotificationStub()

    def pause(notice):
        entered.set()
        assert release.wait(10)
        accepted(notice)

    with ThreadPoolExecutor(max_workers=1) as workers:
        current = workers.submit(once, engine, pause)
        try:
            assert entered.wait(10)
            assert not once(engine, accepted).lease_acquired
        finally:
            release.set()
        assert current.result(timeout=10).notified == 2
    assert len(accepted.receipts) == 2
    print("concurrent worker yielded at PG session lock; first kept lease during relay")


def test_lost_lease_session_cannot_send_following_events(engine):
    entered, release = Event(), Event()
    old_attempts, new_attempts = [], []
    accepted = NotificationStub()

    def pause(notice):
        old_attempts.append(notice.id)
        accepted(notice)
        entered.set()
        assert release.wait(10)

    def recover(notice):
        new_attempts.append(notice.id)
        accepted(notice)

    with ThreadPoolExecutor(max_workers=1) as workers:
        original = workers.submit(once, engine, pause)
        try:
            assert entered.wait(10)
            with engine.connect() as observer:
                pid = observer.execute(sa.text("SELECT pid FROM pg_locks WHERE locktype='advisory' AND granted"
                                               " AND database=(SELECT oid FROM pg_database WHERE datname=current_database())"))
                stopped = observer.scalar(sa.select(sa.func.pg_terminate_backend(pid.scalar_one(), 4000)))
            assert stopped
            assert once(engine, recover).notified == 2
        finally:
            release.set()
        with pytest.raises(sa.exc.DBAPIError) as disconnected:
            original.result(timeout=10)
        assert disconnected.value.connection_invalidated
    assert len(old_attempts) == 1 and len(new_attempts) == 2
    assert old_attempts[0] == new_attempts[0] and len(accepted.receipts) == 2
    print("terminated owning backend; old had only in-flight send; new replay dedup used same event ID")


def test_worker_actual_cli_twice_and_invalid_mode_writes_nothing(engine):
    with engine.begin() as db:
        db.execute(sa.update(docs).values(next_review_at=None))
        db.execute(sa.update(docs).where(docs.c.id == POLICY).values(effective_to=date(2000, 1, 1)))
        db.execute(sa.update(docs).where(docs.c.id == REVIEW).values(next_review_at=datetime(2000, 1, 1, tzinfo=SHANGHAI)))
    env = os.environ | {"KB_SERVICE_ACTOR_ID": str(ACTOR), "KB_NOTICE_ADAPTER": "notification_stub:json_notice"}

    def process(options):
        return subprocess.run([sys.executable, "-m", "worker"], env=options, text=True, capture_output=True, timeout=10)

    failed = process(env | {"KB_OVERDUE_POLICY": "bad"})
    assert failed.returncode != 0 and "must be exclude or label" in failed.stderr
    missing = process(env | {"KB_POLICY_CATEGORY_CODE": "not_a_seeded_category"})
    assert missing.returncode != 0 and "was not found in kb_category" in missing.stderr
    assert statuses(engine)[POLICY] == statuses(engine)[REVIEW] == "active"
    assert not outbox_rows(engine)
    first, second = process(env), process(env)
    assert first.returncode == second.returncode == 0, first.stderr + second.stderr
    records = [json.loads(line) for line in first.stdout.splitlines()]
    assert {n["notice"]["owner_id"] for n in records[:-1]} == {str(OWNER_A), str(OWNER_B)}
    assert records[-1]["result"]["notified"] == 2
    assert json.loads(second.stdout)["result"] == {"lease_acquired": True, "transitioned": 0, "notified": 0}
    print("invalid mode or unknown category leaves DB untouched; CLI stdout first 2 notices and second 0")


def test_category_code_and_expired_policy_upgrade_are_scoped(engine, monkeypatch):
    monkeypatch.delenv("KB_POLICY_CATEGORY_CODE")
    with pytest.raises(ValueError, match="must name"):
        once(engine, NotificationStub())
    with pytest.raises(ValueError, match="explicit timezone"):
        once(engine, NotificationStub(), NEXT_DAY.replace(tzinfo=None), category_code=CATEGORY_CODE)
    with engine.connect() as db:
        query = select_eligible_chunks(KB, SCOPE, staff_visibility(), now=NEXT_DAY, category_code="missing")
        assert db.execute(query).first() is None
    with engine.begin() as db:
        db.execute(sa.update(docs).where(docs.c.id == POLICY).values(status="expired", next_review_at=LAST_SECOND))
        db.execute(sa.update(docs).where(docs.c.id == FOREIGN_ORG)
                   .values(org_id=ORG, effective_to=date(2000, 1, 1)))
    notice = NotificationStub()
    once(engine, notice, category_code=CATEGORY_CODE, zone=ZoneInfo("Asia/Shanghai"))
    assert statuses(engine)[POLICY] == "offline" and statuses(engine)[FOREIGN_ORG] == "active"
    assert {n.new_status for n in notice.receipts.values() if n.document_id == POLICY} == {"offline"}
    assert policy_mode("exclude") == "exclude"
