"""Qdrant — page (state) 단위 벡터 저장.

1 state = 1 point. vector 는 페이지 요약(`page_summary.summarize`)의 임베딩.
DOM element 단위 인덱싱(별도 point)은 하지 않지만, 인덱싱 시점의 actionable 요소
top-N(`element_ranker.select_actionable`)을 payload `elements` 에 같이 실어
/navigate 결정자가 도착 페이지 요소를 미리 알 수 있게 한다.
"""
from __future__ import annotations

import uuid

from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models as qmodels

from core.config import settings


_client: AsyncQdrantClient | None = None
# state_id 와 point id 를 deterministic 하게 매핑 — 같은 state 재업로드 시 자동 overwrite
_POINT_ID_NS = uuid.UUID("3f2504e0-4f89-11d3-9a0c-0305e82c3301")


def _qdrant() -> AsyncQdrantClient:
    global _client
    if _client is None:
        _client = AsyncQdrantClient(url=settings.qdrant_url)
    return _client


def _point_id(state_id: str) -> str:
    return str(uuid.uuid5(_POINT_ID_NS, state_id))


async def ensure_collection() -> None:
    client = _qdrant()
    existing = await client.get_collections()
    names = {c.name for c in existing.collections}
    if settings.qdrant_collection in names:
        return
    await client.create_collection(
        collection_name=settings.qdrant_collection,
        vectors_config=qmodels.VectorParams(
            size=settings.embedding_dim,
            distance=qmodels.Distance.COSINE,
        ),
    )
    await client.create_payload_index(
        collection_name=settings.qdrant_collection,
        field_name="state_id",
        field_schema=qmodels.PayloadSchemaType.KEYWORD,
    )


async def upsert_state(
    state_id: str,
    url: str,
    dom_hash: str,
    summary: str,
    vector: list[float],
    is_login_page: bool = False,
    requires_auth: bool = False,
    elements: list[dict] | None = None,
) -> int:
    """state 1개 = point 1개. 같은 state_id 면 id 충돌로 overwrite."""
    client = _qdrant()
    await client.upsert(
        collection_name=settings.qdrant_collection,
        points=[
            qmodels.PointStruct(
                id=_point_id(state_id),
                vector=vector,
                payload={
                    "state_id": state_id,
                    "url": url,
                    "dom_hash": dom_hash,
                    "summary": summary,
                    "is_login_page": is_login_page,
                    "requires_auth": requires_auth,
                    "elements": elements or [],
                },
            )
        ],
    )
    return 1


async def search(query_vector: list[float], top_k: int = 5) -> list[dict]:
    client = _qdrant()
    result = await client.search(
        collection_name=settings.qdrant_collection,
        query_vector=query_vector,
        limit=top_k,
    )
    return [{"score": hit.score, **(hit.payload or {})} for hit in result]
