"""Optional integration verification against the host's native pgvector ordering."""

import sqlalchemy as sa

from fixture_knowledge import (
    CURRENT, FOREIGN, FOREIGN_ORG, KB, LAST_SECOND, NEXT_DAY, ORG, POLICY, REVIEW, ROLE_HIDDEN, SITE,
    chunks, cid, staff_visibility,
)
from freshness import NOTICE_PREFIX
from notification_stub import NotificationStub
from retrieval import Scope, answer_question, select_eligible_chunks
from test_freshness import engine, examples, once, statuses  # Pytest collects the shared fixtures.


def cited_answer(sources):
    return {
        "answer_markdown": "虚构知识回答",
        "points": ["合成要点"],
        "citations": [{"document_id": source.document_id, "chunk_id": source.chunk_id} for source in sources],
        "refused": False,
    }


def check_ranking(db, distance, now, mode, expected):
    scope, visibility = Scope(ORG, SITE), staff_visibility()
    query = select_eligible_chunks(KB, scope, visibility, now=now, mode=mode)
    rows = db.execute(query.order_by(distance).limit(2)).mappings().all()
    expired = [mode == "label" and item == REVIEW for item in expected]
    assert [row["document_id"] for row in rows] == expected
    assert [row["expired"] for row in rows] == expired

    ids = [row["chunk_id"] for row in rows]
    answer = answer_question(db, KB, scope, visibility, ids, cited_answer, now=now, mode=mode)
    assert [item["document_id"] for item in answer["citations"]] == expected
    assert [item["expired"] for item in answer["citations"]] == expired
    assert answer["answer_markdown"].startswith(NOTICE_PREFIX) == (mode == "label")
    print(f"{now.isoformat()} {mode}: synthetic documents {[item.int for item in expected]}, expired={expired}")


def test_native_pgvector_uses_freshness_and_visibility_before_top_k(engine):
    with engine.begin() as db:
        db.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
        version = db.scalar(sa.text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
        db.exec_driver_sql("ALTER TABLE kb_chunk ADD COLUMN embedding vector(3)")
        for document, embedding in (
            (POLICY, "[1,0,0]"), (ROLE_HIDDEN, "[1,0.01,0]"), (FOREIGN, "[1,0.02,0]"),
            (FOREIGN_ORG, "[1,0.03,0]"), (REVIEW, "[1,0.1,0]"), (CURRENT, "[1,0.2,0]"),
        ):
            db.execute(sa.text("UPDATE kb_chunk SET embedding = CAST(:embedding AS vector(3)) WHERE id = :id"),
                       {"id": cid(document), "embedding": embedding})

    distance = sa.literal_column("kb_chunk.embedding").op("<=>")(sa.literal_column("'[1,0,0]'::vector"))
    with engine.connect() as db:
        print(f"pgvector {version}: native cosine distance (<=>)")
        assert db.scalars(sa.select(chunks.c.id).order_by(distance).limit(2)).all() == [cid(POLICY), cid(ROLE_HIDDEN)]
        check_ranking(db, distance, LAST_SECOND, "exclude", [POLICY, REVIEW])
        check_ranking(db, distance, NEXT_DAY, "exclude", [CURRENT])
        check_ranking(db, distance, NEXT_DAY, "label", [REVIEW, CURRENT])

    assert once(engine, NotificationStub()).transitioned == 2
    stored = statuses(engine)
    assert (stored[POLICY], stored[REVIEW]) == ("offline", "review_overdue")
    with engine.connect() as db:
        print("Worker states: offline, review_overdue")
        check_ranking(db, distance, NEXT_DAY, "exclude", [CURRENT])
        check_ranking(db, distance, NEXT_DAY, "label", [REVIEW, CURRENT])
