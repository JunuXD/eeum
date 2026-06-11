"""기존 Qdrant 컬렉션에 sparse vector 도입 — 재크롤/재요약/임베딩 비용 0.

Qdrant 1.12 는 기존 컬렉션에 sparse 설정을 in-place 추가할 수 없으므로:
  - sparse 설정이 없으면: 임시 컬렉션 경유 안전 마이그레이션
      src → tmp 전체 복사(sparse 는 payload summary+url 로 계산) → 검증 →
      src 삭제·재생성(sparse 포함) → tmp → src 복귀 → 검증 → tmp 삭제
    중간에 죽어도 데이터는 항상 src 또는 tmp 한쪽에 온전히 존재.
  - sparse 설정이 이미 있으면: update_vectors 로 sparse 만 백필 (멱등).

사용:
  docker exec server-api-1 python -m tools.backfill_sparse
"""
from __future__ import annotations

import asyncio

from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models as qmodels

from core.config import settings
from services import vector_store


_BATCH = 64
_TMP = None  # main 에서 settings 기반으로 설정


def _to_point(p, with_sparse: bool = True) -> qmodels.PointStruct:
    payload = p.payload or {}
    dense = p.vector if isinstance(p.vector, list) else (p.vector or {}).get("")
    vectors: dict = {"": dense}
    if with_sparse:
        sv = vector_store.sparse_vector(
            payload.get("summary") or "", payload.get("url") or ""
        )
        if sv is not None:
            vectors[vector_store.SPARSE_NAME] = sv
    return qmodels.PointStruct(id=p.id, vector=vectors, payload=payload)


async def _copy_all(client: AsyncQdrantClient, src: str, dst: str) -> int:
    copied = 0
    offset = None
    while True:
        points, offset = await client.scroll(
            collection_name=src,
            limit=_BATCH,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        if not points:
            break
        await client.upsert(
            collection_name=dst, points=[_to_point(p) for p in points]
        )
        copied += len(points)
        print(f"  {src} → {dst}: {copied}")
        if offset is None:
            break
    return copied


async def _create(client: AsyncQdrantClient, name: str) -> None:
    await client.create_collection(
        collection_name=name,
        vectors_config=qmodels.VectorParams(
            size=settings.embedding_dim, distance=qmodels.Distance.COSINE
        ),
        sparse_vectors_config=vector_store._sparse_config(),
    )
    await client.create_payload_index(
        collection_name=name,
        field_name="state_id",
        field_schema=qmodels.PayloadSchemaType.KEYWORD,
    )


async def _count(client: AsyncQdrantClient, name: str) -> int:
    return (await client.count(collection_name=name, exact=True)).count


async def _migrate(client: AsyncQdrantClient, src: str) -> None:
    tmp = f"{src}_sparse_migration"
    names = {c.name for c in (await client.get_collections()).collections}
    if tmp in names:
        await client.delete_collection(tmp)  # 이전 중단 잔재 — src 가 원본이므로 안전
    await _create(client, tmp)

    n_src = await _count(client, src)
    copied = await _copy_all(client, src, tmp)
    n_tmp = await _count(client, tmp)
    if n_tmp != n_src:
        raise RuntimeError(f"복사 검증 실패: src={n_src} tmp={n_tmp} — src 는 그대로 둠")

    await client.delete_collection(src)
    await _create(client, src)
    await _copy_all(client, tmp, src)
    n_back = await _count(client, src)
    if n_back != n_src:
        raise RuntimeError(
            f"복귀 검증 실패: 원본 {n_src} vs 복귀 {n_back} — tmp '{tmp}' 에 전체 데이터 보존됨"
        )
    await client.delete_collection(tmp)
    print(f"마이그레이션 완료: {n_back}개 포인트 (dense+sparse)")


async def _backfill_only(client: AsyncQdrantClient, name: str) -> None:
    total = 0
    skipped = 0
    offset = None
    while True:
        points, offset = await client.scroll(
            collection_name=name,
            limit=_BATCH,
            offset=offset,
            with_payload=["summary", "url"],
            with_vectors=False,
        )
        if not points:
            break
        batch: list[qmodels.PointVectors] = []
        for p in points:
            payload = p.payload or {}
            sv = vector_store.sparse_vector(
                payload.get("summary") or "", payload.get("url") or ""
            )
            if sv is None:
                skipped += 1
                continue
            batch.append(
                qmodels.PointVectors(id=p.id, vector={vector_store.SPARSE_NAME: sv})
            )
        if batch:
            await client.update_vectors(collection_name=name, points=batch)
            total += len(batch)
            print(f"  …{total} updated")
        if offset is None:
            break
    print(f"백필 완료: sparse {total}개 갱신, {skipped}개 스킵(빈 summary)")


async def main() -> None:
    client = vector_store._qdrant()
    name = settings.qdrant_collection
    info = await client.get_collection(name)
    sparse_cfg = info.config.params.sparse_vectors or {}
    if vector_store.SPARSE_NAME not in sparse_cfg:
        print(f"'{name}' 에 sparse 설정 없음 → 임시 컬렉션 경유 마이그레이션")
        await _migrate(client, name)
    else:
        print(f"'{name}' 에 sparse 설정 있음 → update_vectors 백필만")
        await _backfill_only(client, name)


if __name__ == "__main__":
    asyncio.run(main())
