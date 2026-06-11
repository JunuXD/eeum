import time

from fastapi import APIRouter, Query

from core.config import settings
from models.schemas import AdminStatesResponse, TokenUsage
from services import graph, metrics, vector_store


router = APIRouter(prefix="/admin", tags=["admin"])


@router.post("/reset")
async def reset() -> dict:
    """Qdrant dom_elements + Neo4j State/NAVIGATES_TO 삭제. 세션/대화는 보존."""

    qclient = vector_store._qdrant()
    try:
        await qclient.delete_collection(collection_name=settings.qdrant_collection)
    except Exception:
        pass
    await vector_store.ensure_collection()

    async with graph._drv().session() as s:
        await s.run("MATCH (n:State) DETACH DELETE n")

    return {
        "status": "ok",
        "qdrant_recreated": True,
        "neo4j_cleared": True,
    }


@router.get("/stats")
async def stats() -> dict:
    qclient = vector_store._qdrant()
    info = await qclient.get_collection(settings.qdrant_collection)

    async with graph._drv().session() as s:
        r1 = await s.run("MATCH (n:State) RETURN count(n) AS c")
        rec1 = await r1.single()
        state_count = int(rec1["c"]) if rec1 else 0

        r2 = await s.run("MATCH ()-[r:NAVIGATES_TO]->() RETURN count(r) AS c")
        rec2 = await r2.single()
        edge_count = int(rec2["c"]) if rec2 else 0

    return {
        "qdrant_points": info.points_count,
        "neo4j_states": state_count,
        "neo4j_edges": edge_count,
    }


@router.get("/states", response_model=AdminStatesResponse)
async def states(limit: int = Query(default=5000, ge=1, le=5000)) -> AdminStatesResponse:
    metrics.start()
    t0 = time.perf_counter()
    result = await graph.list_states(limit)
    return AdminStatesResponse(
        states=result,
        processing_ms=int((time.perf_counter() - t0) * 1000),
        tokens=TokenUsage(**metrics.snapshot()),
    )
