"""Qdrant — page (state) 단위 벡터 저장.

1 state = 1 point. vector 는 페이지 요약(`page_summary.summarize`)의 임베딩.
DOM element 단위 point/vector 는 만들지 않지만, 2차 재랭킹용으로 노이즈를 줄인
element_names 목록과 D2Snap-style target_elements를 state payload 에 저장한다.
"""
from __future__ import annotations

import uuid

from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models as qmodels

from core.config import settings


_client: AsyncQdrantClient | None = None


def _qdrant() -> AsyncQdrantClient:
    global _client
    if _client is None:
        _client = AsyncQdrantClient(url=settings.qdrant_url)
    return _client


async def _point_id_for_state(client: AsyncQdrantClient, state_id: str) -> str:
    points, _ = await client.scroll(
        collection_name=settings.qdrant_collection,
        scroll_filter=qmodels.Filter(
            must=[
                qmodels.FieldCondition(
                    key="state_id",
                    match=qmodels.MatchValue(value=state_id),
                )
            ]
        ),
        limit=1,
        with_payload=False,
        with_vectors=False,
    )
    return str(points[0].id) if points else str(uuid.uuid4())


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
    summary: str,
    vector: list[float],
    element_names: list[str] | None = None,
    target_elements: list[dict] | None = None,
    page_identity: dict | None = None,
    is_login_page: bool = False,
    requires_auth: bool = False,
    rerank_vector: list[float] | None = None,
) -> int:
    """state 1개 = point 1개. 같은 state_id의 기존 point를 찾아 overwrite.

    rerank_vector: 2차 재랭킹용 rerank_text 임베딩. 인제스트 때 1회 계산해 두면
    /navigate 가 요청마다 후보 30개를 다시 임베딩하지 않아도 된다.
    """
    client = _qdrant()
    point_id = await _point_id_for_state(client, state_id)
    await client.upsert(
        collection_name=settings.qdrant_collection,
        points=[
            qmodels.PointStruct(
                id=point_id,
                vector=vector,
                payload={
                    "state_id": state_id,
                    "url": url,
                    "summary": summary,
                    "element_names": element_names or [],
                    "target_elements": target_elements or [],
                    "page_identity": page_identity or {},
                    "is_login_page": is_login_page,
                    "requires_auth": requires_auth,
                    "rerank_vector": rerank_vector or [],
                },
            )
        ],
    )
    return 1


async def heal_target_element(
    state_id: str,
    *,
    old_xpath: str | None,
    new_xpath: str,
    new_text: str | None,
    new_locator: dict | None,
) -> bool:
    """클라이언트 resolver 가 보정 매칭한 요소의 저장 descriptor 를 현재 DOM 값으로 교체.

    기존 항목은 old_xpath 로 식별하고, 없으면 새 locator 의 (role, accessible_name)
    이 같은 항목을 찾는다. 둘 다 없으면 갱신하지 않는다 (무근거 추가 방지).
    """
    client = _qdrant()
    points, _ = await client.scroll(
        collection_name=settings.qdrant_collection,
        scroll_filter=qmodels.Filter(
            must=[
                qmodels.FieldCondition(
                    key="state_id",
                    match=qmodels.MatchValue(value=state_id),
                )
            ]
        ),
        limit=1,
        with_payload=True,
        with_vectors=False,
    )
    if not points:
        return False
    point = points[0]
    targets = list((point.payload or {}).get("target_elements") or [])

    def _matches(entry: dict) -> bool:
        if old_xpath and entry.get("xpath") == old_xpath:
            return True
        if new_locator:
            locator = entry.get("semantic_locator") or {}
            return (
                locator.get("role") == new_locator.get("role")
                and locator.get("accessible_name")
                and locator.get("accessible_name") == new_locator.get("accessible_name")
            )
        return False

    index = next((i for i, t in enumerate(targets) if isinstance(t, dict) and _matches(t)), None)
    if index is None:
        return False
    entry = dict(targets[index])
    entry["xpath"] = new_xpath
    if new_text is not None:
        entry["text"] = new_text
    if new_locator is not None:
        entry["semantic_locator"] = new_locator
    targets[index] = entry
    await client.set_payload(
        collection_name=settings.qdrant_collection,
        payload={"target_elements": targets},
        points=[point.id],
    )
    return True


async def search(query_vector: list[float], top_k: int = 5) -> list[dict]:
    client = _qdrant()
    result = await client.search(
        collection_name=settings.qdrant_collection,
        query_vector=query_vector,
        limit=top_k,
    )
    return [{"score": hit.score, **(hit.payload or {})} for hit in result]
