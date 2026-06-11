"""Qdrant — page (state) 단위 벡터 저장.

1 state = 1 point. dense vector 는 페이지 요약(`page_summary.summarize`)의 임베딩,
sparse vector("sparse", IDF modifier) 는 요약+URL 토큰 — 의미가 거의 같은 형제 문서
(정부24 지적도/토지대장 등)를 정확 토큰 일치로 구분하는 하이브리드 검색용.
DOM element 단위 인덱싱(별도 point)은 하지 않지만, 인덱싱 시점의 actionable 요소
top-N(`element_ranker.select_actionable`)을 payload `elements` 에 같이 실어
/navigate 결정자가 도착 페이지 요소를 미리 알 수 있게 한다.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
import zlib
from urllib.parse import urlparse

from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models as qmodels

from core.config import settings


_log = logging.getLogger("eeum.vector_store")

_client: AsyncQdrantClient | None = None
# state_id 와 point id 를 deterministic 하게 매핑 — 같은 state 재업로드 시 자동 overwrite
_POINT_ID_NS = uuid.UUID("3f2504e0-4f89-11d3-9a0c-0305e82c3301")

SPARSE_NAME = "sparse"
_TOKEN_RE = re.compile(r"[0-9a-zA-Z가-힣]+")
_HANGUL_RE = re.compile(r"[가-힣]")
# 한국어 조사 결합("지적도를"≈"지적도") 흡수용 문자 bigram 의 상대 가중치
_BIGRAM_W = 0.4
# URL path/query 토큰 (srvcId, transferReport 등 식별자) 가중치
_URL_TOKEN_W = 0.7


def _qdrant() -> AsyncQdrantClient:
    global _client
    if _client is None:
        _client = AsyncQdrantClient(url=settings.qdrant_url)
    return _client


def _point_id(state_id: str) -> str:
    return str(uuid.uuid5(_POINT_ID_NS, state_id))


def sparse_vector(text: str, url: str = "") -> qmodels.SparseVector | None:
    """요약/질의 텍스트 (+URL 토큰) → sparse vector. IDF 는 Qdrant modifier 가 계산.

    토큰 index 는 crc32 해시 — 어휘 사전 불필요, 충돌 확률은 코퍼스 규모(수천)에서 무시.
    """
    weights: dict[int, float] = {}

    # presence 가중 (max, 합산 아님) — 흔한 단어("등본/발급")의 단순 반복이
    # 희귀 식별 토큰("지적도", IDF 높음)을 누르는 형제 문서 오랭킹 방지
    def _add(tok: str, w: float) -> None:
        idx = zlib.crc32(tok.encode("utf-8")) & 0x7FFFFFFF
        weights[idx] = max(weights.get(idx, 0.0), w)

    for tok in _TOKEN_RE.findall((text or "").lower()):
        if len(tok) < 2 and not _HANGUL_RE.search(tok):
            continue  # 1글자 라틴/숫자는 노이즈
        _add(tok, 1.0)
        if _HANGUL_RE.search(tok) and len(tok) >= 3:
            for i in range(len(tok) - 1):
                _add(tok[i : i + 2], _BIGRAM_W)

    if url:
        try:
            p = urlparse(url)
            url_text = f"{p.path} {p.query}"
        except Exception:
            url_text = ""
        for tok in _TOKEN_RE.findall(url_text.lower()):
            if len(tok) >= 2:
                _add(tok, _URL_TOKEN_W)

    if not weights:
        return None
    return qmodels.SparseVector(
        indices=list(weights.keys()), values=list(weights.values())
    )


def _sparse_config() -> dict:
    return {
        SPARSE_NAME: qmodels.SparseVectorParams(
            modifier=qmodels.Modifier.IDF,
        )
    }


async def ensure_collection() -> None:
    client = _qdrant()
    existing = await client.get_collections()
    names = {c.name for c in existing.collections}
    if settings.qdrant_collection not in names:
        await client.create_collection(
            collection_name=settings.qdrant_collection,
            vectors_config=qmodels.VectorParams(
                size=settings.embedding_dim,
                distance=qmodels.Distance.COSINE,
            ),
            sparse_vectors_config=_sparse_config(),
        )
        await client.create_payload_index(
            collection_name=settings.qdrant_collection,
            field_name="state_id",
            field_schema=qmodels.PayloadSchemaType.KEYWORD,
        )
        return
    # 기존 컬렉션에 sparse 설정이 없으면 경고만 — Qdrant 1.12 는 in-place 추가를
    # 지원하지 않아 마이그레이션(tools.backfill_sparse)이 필요. search 는 sparse
    # 실패 시 dense 단독으로 강등되므로 서비스는 계속 동작한다.
    info = await client.get_collection(settings.qdrant_collection)
    sparse_cfg = info.config.params.sparse_vectors or {}
    if SPARSE_NAME not in sparse_cfg:
        _log.warning(
            "collection '%s' has no sparse vectors — run `python -m tools.backfill_sparse` to migrate",
            settings.qdrant_collection,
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
    vectors: dict = {"": vector}
    sv = sparse_vector(summary, url)
    if sv is not None:
        vectors[SPARSE_NAME] = sv
    await client.upsert(
        collection_name=settings.qdrant_collection,
        points=[
            qmodels.PointStruct(
                id=_point_id(state_id),
                vector=vectors,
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


async def search(
    query_vector: list[float], top_k: int = 5, query_text: str | None = None
) -> list[dict]:
    """하이브리드 검색. dense cosine 이 기본 순위/`score`, sparse 는 `sparse_norm`
    (0~1, 질의별 max 정규화) 별도 필드로만 반환 — 기존 score 스케일(임계치·boost
    산식)을 깨지 않고 caller 의 rerank 가 가중 합산한다.

    sparse 전용 hit (dense top-k 밖) 는 score=0.0 으로 뒤에 덧붙음.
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
        # sparse 미백필/미설정 등 — dense 단독으로 우아하게 강등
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
