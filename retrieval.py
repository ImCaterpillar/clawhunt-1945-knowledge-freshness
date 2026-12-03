"""Apply freshness to authorized chunk queries and cited answers."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Table, and_, or_, select
from sqlalchemy.engine import Connection
from sqlalchemy.sql import ColumnElement

from freshness import (
    NO_SOURCES, NOTICE_PREFIX, clock, external_policy_code, overdue_at, past_policy_end, policy_category_rows,
    policy_mode,
)


@dataclass(frozen=True)
class KnowledgeTables:
    documents: Table
    categories: Table
    versions: Table
    chunks: Table


@dataclass(frozen=True)
class Scope:
    org_id: UUID
    site_id: UUID | None


@dataclass(frozen=True)
class Source:
    chunk_id: UUID
    document_id: UUID
    title: str
    version_no: int
    heading_path: tuple[str, ...]
    page_from: int | None
    page_to: int | None
    text: str
    expired: bool


def _scoped(table, scope):
    return and_(table.c.org_id == scope.org_id, table.c.deleted_at.is_(None),
                or_(table.c.site_id.is_(None), table.c.site_id == scope.site_id))


def select_eligible_chunks(
    kb: KnowledgeTables, scope: Scope, visibility: ColumnElement, *, mode: str | None = None,
    now=None, zone=None, category_code=None,
):
    """Compose before the keyword/vector top-k, and reuse for authorized source reads."""
    policy = policy_mode(mode)
    now, today = clock(now, zone)
    code = external_policy_code(category_code)
    docs, versions, chunks = kb.documents, kb.versions, kb.chunks
    expired = overdue_at(docs, now)
    links = chunks.join(versions, and_(
        chunks.c.version_id == versions.c.id, chunks.c.document_id == versions.c.document_id,
        chunks.c.org_id == versions.c.org_id,
    )).join(docs, and_(
        docs.c.id == versions.c.document_id, docs.c.current_version_id == versions.c.id,
        docs.c.org_id == versions.c.org_id,
    ))
    query = select(
        chunks.c.id.label("chunk_id"), docs.c.id.label("document_id"), docs.c.title,
        versions.c.version_no, chunks.c.heading_path, chunks.c.page_from, chunks.c.page_to,
        chunks.c.text, expired.label("expired"),
    ).select_from(links).where(
        _scoped(docs, scope), _scoped(versions, scope), _scoped(chunks, scope), visibility,
        versions.c.is_current.is_(True), chunks.c.is_active.is_(True),
        docs.c.status.in_(("active", "review_overdue")),
        policy_category_rows(kb.categories, code).correlate(None).exists(),
        ~past_policy_end(docs, kb.categories, code, today),
    )
    if policy == "exclude":
        query = query.where(~expired)
    if len(query.get_final_froms()) != 1:
        raise ValueError("Visibility predicates must correlate additional tables to the knowledge rows")
    return query


def _refusal(response=None):
    return {**(response or {}), "answer_markdown": NO_SOURCES, "points": [], "citations": [], "refused": True}


def _finish(response: dict, sources: tuple[Source, ...]) -> dict:
    permitted = {source.chunk_id: source for source in sources}
    if response.get("refused"):
        return _refusal(response)
    citations = []
    for item in response.get("citations") or ():
        try:
            source = permitted.get(UUID(str(item["chunk_id"])))
            document = UUID(str(item["document_id"]))
        except (ValueError, KeyError, TypeError):
            return _refusal(response)
        if source is None or document != source.document_id:
            return _refusal(response)
        citations.append({**item, "expired": source.expired})
    answer = response.get("answer_markdown")
    if not citations or not isinstance(answer, str) or not answer.strip():
        return _refusal(response)
    if any(source.expired for source in sources) and not answer.startswith(NOTICE_PREFIX):
        answer = f"{NOTICE_PREFIX}\n{answer}"
    return {**response, "answer_markdown": answer, "citations": citations}


def answer_question(
    db: Connection, kb: KnowledgeTables, scope: Scope, visibility: ColumnElement,
    ranked_chunk_ids: Sequence[UUID], answer_from_sources: Callable[[tuple[Source, ...]], dict], **policy_options,
) -> dict:
    """Recheck authorization and freshness, then decorate the host's validated answer."""
    ordered = tuple(dict.fromkeys(ranked_chunk_ids))
    if not ordered:
        return _refusal()
    query = select_eligible_chunks(kb, scope, visibility, **policy_options)
    rows = db.execute(query.where(kb.chunks.c.id.in_(ordered))).mappings()
    sources = {row["chunk_id"]: Source(**{**row, "heading_path": tuple(row["heading_path"] or ())}) for row in rows}
    permitted = tuple(sources[key] for key in ordered if key in sources)
    if not permitted:
        return _refusal()
    return _finish(answer_from_sources(permitted), permitted)
