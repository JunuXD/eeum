"""Qdrant — page (state) 단위 벡터 저장.

1 state = 1 point. dense vector 는 페이지 요약(`page_summary.summarize`)의 임베딩,
sparse vector("sparse", IDF modifier) 는 요약+element_names+URL 토큰 — 의미가 거의
같은 형제 문서(정부24 지적도/토지대장 등)를 정확 토큰 일치로 구분하는 하이브리드용.
DOM element 단위 point/vector 는 만들지 않지만, 2차 재랭킹용으로 노이즈를 줄인
element_names 목록과 D2Snap-style target_elements를 state payload 에 저장한다.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
import zlib

from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models as qmodels

from core.config import settings


_log = logging.getLogger("eeum.vector_store")
_client: AsyncQdrantClient | None = None

SPARSE_NAME = "sparse"
_TOKEN_RE = re.compile(r"[0-9a-zA-Z가-힣]+")
_HANGUL_RE = re.compile(r"[가-힣]")
# 한국어 조사 결합("지적도를"≈"지적도") 흡수용 문자 bigram 의 상대 가중치
_BIGRAM_W = 0.4
_URL_TOKEN_W = 0.7


def sparse_vector(text: str, url: str = "") -> qmodels.SparseVector | None:
    """요약/질의 텍스트 (+URL 토큰) → sparse vector. IDF 는 Qdrant modifier 가 계산.

    토큰 index 는 crc32 해시 — 어휘 사전 불필요, 충돌 확률은 코퍼스 규모(수천)에서 무시.
    presence 가중(max, 합산 아님) — 흔한 단어("등본/발급")의 단순 반복이 희귀 식별
    토큰("지적도", IDF 높음)을 누르는 형제 문서 오랭킹 방지.
    """
    weights: dict[int, float] = {}

    def _add(tok: str, w: float) -> None:
        idx = zlib.crc32(tok.encode("utf-8")) & 0x7FFFFFFF
        weights[idx] = max(weights.get(idx, 0.0), w)

    for tok in _TOKEN_RE.findall((text or "").lower()):
        if len(tok) < 2 and not _HANGUL_RE.search(tok):
            continue
        _add(tok, 1.0)
        if _HANGUL_RE.search(tok) and len(tok) >= 3:
            for i in range(len(tok) - 1):
                _add(tok[i : i + 2], _BIGRAM_W)
    if url:
        for tok in _TOKEN_RE.findall(url.lower()):
            if len(tok) >= 2:
                _add(tok, _URL_TOKEN_W)
    if not weights:
        return None
    return qmodels.SparseVector(
        indices=list(weights.keys()), values=list(weights.values())
    )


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
        info = await client.get_collection(settings.qdrant_collection)
        if SPARSE_NAME not in (info.config.params.sparse_vectors or {}):
            # Qdrant 1.12 는 기존 컬렉션에 sparse 추가를 미지원 — 재크롤/마이그레이션 필요.
            # search 는 sparse 실패 시 dense 단독으로 강등되므로 서비스는 계속 동작.
            _log.warning(
                "collection '%s' has no sparse vectors — hybrid search degraded to dense-only",
                settings.qdrant_collection,
            )
        return
    await client.create_collection(
        collection_name=settings.qdrant_collection,
        vectors_config=qmodels.VectorParams(
            size=settings.embedding_dim,
            distance=qmodels.Distance.COSINE,
        ),
        sparse_vectors_config={
            SPARSE_NAME: qmodels.SparseVectorParams(modifier=qmodels.Modifier.IDF),
        },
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
    vectors: dict = {"": vector}
    # sparse 소스 = 요약 + element_names + URL 토큰 — 형제 문서를 가르는 식별
    # 토큰("지적도" 등)은 요소 이름에 가장 잘 나타난다
    sv = sparse_vector(
        f"{summary} {' '.join(element_names or [])}", url
    )
    if sv is not None:
        vectors[SPARSE_NAME] = sv
    await client.upsert(
        collection_name=settings.qdrant_collection,
        points=[
            qmodels.PointStruct(
                id=point_id,
                vector=vectors,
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


async def search(
    query_vector: list[float], top_k: int = 5, query_text: str | None = None
) -> list[dict]:
    """하이브리드 검색. dense cosine 이 기본 순위/`score`, sparse 는 `sparse_norm`
    (0~1, 질의별 max 정규화) 별도 필드로만 반환 — 기존 score 스케일(임계치·boost
    산식)을 깨지 않고 caller 의 rerank 가 가중 합산한다.

    sparse 전용 hit (dense top-k 밖) 는 score=0.0 으로 뒤에 덧붙음.
    query_text 없으면 dense 단독 (기존 동작과 동일).
    """
    client = _qdrant()
    dense_task = client.search(
        collection_name=settings.qdrant_collection,
        query_vector=query_vector,
        limit=top_k,
    )

    sv = sparse_vector(query_text) if query_text else None
    if sv is None:
        dense_hits = await dense_task
        return [
            {"score": h.score, "sparse_norm": 0.0, **(h.payload or {})}
            for h in dense_hits
        ]

    sparse_task = client.search(
        collection_name=settings.qdrant_collection,
        query_vector=qmodels.NamedSparseVector(name=SPARSE_NAME, vector=sv),
        limit=top_k,
    )
    dense_hits, sparse_res = await asyncio.gather(
        dense_task, sparse_task, return_exceptions=True
    )
    if isinstance(dense_hits, BaseException):
        raise dense_hits
    if isinstance(sparse_res, BaseException):
        # sparse 미설정 컬렉션 등 — dense 단독으로 우아하게 강등
        _log.warning("sparse search failed (%s) — dense only", sparse_res)
        sparse_res = []

    out = [
        {"score": h.score, "sparse_norm": 0.0, **(h.payload or {})}
        for h in dense_hits
    ]
    if sparse_res:
        smax = max(h.score for h in sparse_res) or 1.0
        by_sid = {o.get("state_id"): o for o in out}
        for h in sparse_res:
            payload = h.payload or {}
            sid = payload.get("state_id")
            norm = h.score / smax
            if sid in by_sid:
                by_sid[sid]["sparse_norm"] = norm
            else:
                out.append({"score": 0.0, "sparse_norm": norm, **payload})
    return out
